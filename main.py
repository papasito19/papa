import asyncio
import json
import os
import boto3
from botocore.config import Config
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse

app = FastAPI()

SECRET_TOKEN = os.getenv("MONITOR_TOKEN", "")
B2_ENDPOINT = os.getenv("B2_ENDPOINT", "")
B2_KEY_ID = os.getenv("B2_KEY_ID", "")
B2_APP_KEY = os.getenv("B2_APP_KEY", "")
B2_BUCKET = os.getenv("B2_BUCKET", "")
B2_REGION = os.getenv("B2_REGION", "us-east-005")

s3 = (
    boto3.client(
        "s3",
        endpoint_url=B2_ENDPOINT,
        aws_access_key_id=B2_KEY_ID,
        aws_secret_access_key=B2_APP_KEY,
        config=Config(signature_version="s3v4"),
        region_name=B2_REGION,
    )
    if B2_ENDPOINT and B2_KEY_ID and B2_APP_KEY
    else None
)

agent_ws: WebSocket | None = None
viewers: set[WebSocket] = set()
stream_state = {"screen": False, "cam": False, "mic": False}


@app.get("/")
async def get_dashboard():
    with open("index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/api/agent-code")
async def get_agent_code(token: str = Query(...)):
    if not SECRET_TOKEN or token != SECRET_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")
    with open("agent.py", "r", encoding="utf-8") as f:
        return PlainTextResponse(f.read())


@app.post("/api/upload")
async def upload_vault_item(request: Request, key: str = Query(...), token: str = Query(...)):
    if not SECRET_TOKEN or token != SECRET_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not s3 or not B2_BUCKET:
        raise HTTPException(status_code=500, detail="Backblaze B2 env vars not configured")
    body = await request.body()
    ctype = "image/jpeg" if key.endswith(".jpg") else "application/json"
    try:
        s3.put_object(Bucket=B2_BUCKET, Key=key, Body=body, ContentType=ctype)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True}


@app.get("/api/vault")
async def get_vault_items(date: str = Query(...), token: str = Query(...)):
    if not SECRET_TOKEN or token != SECRET_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not s3 or not B2_BUCKET:
        raise HTTPException(status_code=500, detail="Backblaze B2 env vars not configured")

    results = {"snaps": [], "logs": []}
    for category in ("snaps", "logs"):
        resp = s3.list_objects_v2(Bucket=B2_BUCKET, Prefix=f"{category}/{date}/")
        for obj in resp.get("Contents", []):
            url = s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": B2_BUCKET, "Key": obj["Key"]},
                ExpiresIn=900,
            )
            results[category].append(
                {
                    "key": obj["Key"],
                    "name": obj["Key"].split("/")[-1],
                    "size": obj["Size"],
                    "url": url,
                }
            )
    return results


@app.websocket("/ws/agent")
async def agent_endpoint(ws: WebSocket, token: str = Query(...)):
    global agent_ws
    if not SECRET_TOKEN or token != SECRET_TOKEN:
        await ws.close(code=1008)
        return
    await ws.accept()
    agent_ws = ws

    if not viewers:
        for k in stream_state:
            stream_state[k] = False
    else:
        for k, v in stream_state.items():
            await ws.send_text(json.dumps({"action": "toggle", "target": k, "value": v}))

    await broadcast_text(json.dumps({"type": "status", "online": True}))
    await broadcast_text(json.dumps({"type": "state", **stream_state}))

    try:
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                await broadcast_bytes(message["bytes"])
            elif message.get("text") is not None:
                await broadcast_text(message["text"])
    except Exception:
        pass
    finally:
        if agent_ws is ws:
            agent_ws = None
            await broadcast_text(json.dumps({"type": "status", "online": False}))


@app.websocket("/ws/viewer")
async def viewer_endpoint(ws: WebSocket, token: str = Query(...)):
    if not SECRET_TOKEN or token != SECRET_TOKEN:
        await ws.close(code=1008)
        return
    await ws.accept()
    viewers.add(ws)
    await ws.send_text(json.dumps({"type": "status", "online": agent_ws is not None}))
    await ws.send_text(json.dumps({"type": "state", **stream_state}))

    try:
        while True:
            raw_cmd = await ws.receive_text()
            try:
                cmd = json.loads(raw_cmd)
            except Exception:
                continue

            if cmd.get("action") == "toggle" and cmd.get("target") in stream_state:
                stream_state[cmd["target"]] = bool(cmd.get("value"))
                await broadcast_text(json.dumps({"type": "state", **stream_state}))

            if agent_ws:
                try:
                    await agent_ws.send_text(json.dumps(cmd))
                except Exception:
                    pass
    except WebSocketDisconnect:
        pass
    finally:
        viewers.discard(ws)
        if not viewers:
            for k in stream_state:
                stream_state[k] = False
            if agent_ws:
                for k in stream_state:
                    try:
                        await agent_ws.send_text(json.dumps({"action": "toggle", "target": k, "value": False}))
                    except Exception:
                        pass


async def broadcast_bytes(data: bytes):
    if not viewers:
        return
    targets = list(viewers)
    results = await asyncio.gather(
        *(asyncio.wait_for(v.send_bytes(data), timeout=1.5) for v in targets),
        return_exceptions=True,
    )
    for v, res in zip(targets, results):
        if isinstance(res, Exception):
            viewers.discard(v)


async def broadcast_text(data: str):
    if not viewers:
        return
    targets = list(viewers)
    results = await asyncio.gather(
        *(asyncio.wait_for(v.send_text(data), timeout=1.5) for v in targets),
        return_exceptions=True,
    )
    for v, res in zip(targets, results):
        if isinstance(res, Exception):
            viewers.discard(v)

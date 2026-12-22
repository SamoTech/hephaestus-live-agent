import os
import re
import json
import base64
import asyncio
import warnings
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from google import genai
from google.genai import types

from config.settings import (
    GEMINI_API_KEY,
    GEMINI_MODEL,
    HOST,
    PORT,
    LOG_LEVEL,
    CORS_ORIGINS,
    APP_NAME,
    APP_VERSION,
    APP_DESCRIPTION,
)
from config.prompts import get_prompt, list_skills

load_dotenv()

# Suppress noisy SDK warnings about non-data parts
warnings.filterwarnings("ignore", message=".*non-data parts.*")
warnings.filterwarnings("ignore", message=".*non-text parts.*")

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description=APP_DESCRIPTION,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Gemini client ---
client = None
if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)
else:
    print("[WARNING] GEMINI_API_KEY is not set. AI features will be disabled.")

# --- Live session config ---
LIVE_CONFIG = types.LiveConnectConfig(
    response_modalities=["AUDIO"],
    system_instruction=get_prompt("default"),
)

# Thought pattern: Gemini leaks thoughts as **Title Case** text parts
_THOUGHT_RE = re.compile(r"^\*\*[A-Z][^*]+\*\*")


def is_thought(text: str) -> bool:
    return bool(_THOUGHT_RE.match(text.strip()))


async def ws_to_gemini(ws: WebSocket, session):
    try:
        while True:
            msg = await ws.receive_text()
            data = json.loads(msg)
            if data.get("type") == "text":
                await session.send(input=data["text"], end_of_turn=True)
            elif data.get("type") == "image":
                await session.send(
                    input={
                        "mime_type": data.get("mime_type", "image/jpeg"),
                        "data": data["data"],
                    }
                )
    except WebSocketDisconnect:
        pass
    except Exception as e:
        if "10054" not in str(e) and "connection_lost" not in str(e).lower():
            print(f"[ws_to_gemini] Error: {e}")


async def gemini_to_ws(ws: WebSocket, session):
    audio_started = False
    try:
        async for response in session.receive():

            # --- Primary path: top-level raw PCM audio ---
            try:
                raw = response.data
                if raw:
                    audio_b64 = base64.b64encode(raw).decode("utf-8")
                    await ws.send_text(
                        json.dumps(
                            {
                                "type": "model_audio",
                                "data": audio_b64,
                                "mime_type": "audio/pcm;rate=24000",
                            }
                        )
                    )
                    if not audio_started:
                        audio_started = True
                        await ws.send_text(json.dumps({"type": "audio_start"}))
            except Exception:
                pass

            # --- Secondary path: server_content parts ---
            try:
                sc = response.server_content
                if sc:
                    model_turn = getattr(sc, "model_turn", None)
                    if model_turn:
                        for part in getattr(model_turn, "parts", []) or []:
                            if getattr(part, "thought", False):
                                continue
                            if hasattr(part, "text") and part.text:
                                if not is_thought(part.text):
                                    await ws.send_text(
                                        json.dumps(
                                            {
                                                "type": "model_text",
                                                "text": part.text,
                                            }
                                        )
                                    )
                            if hasattr(part, "inline_data") and part.inline_data:
                                try:
                                    audio_b64 = base64.b64encode(
                                        part.inline_data.data
                                    ).decode("utf-8")
                                    await ws.send_text(
                                        json.dumps(
                                            {
                                                "type": "model_audio",
                                                "data": audio_b64,
                                                "mime_type": getattr(
                                                    part.inline_data,
                                                    "mime_type",
                                                    "audio/pcm;rate=24000",
                                                ),
                                            }
                                        )
                                    )
                                except Exception:
                                    pass
            except Exception:
                pass

    except WebSocketDisconnect:
        pass
    except Exception as e:
        if "10054" not in str(e) and "connection_lost" not in str(e).lower():
            print(f"[gemini_to_ws] Error: {e}")


@app.get("/")
async def root():
    return {
        "service": APP_NAME,
        "version": APP_VERSION,
        "status": "running",
        "gemini_configured": bool(client),
        "active_model": GEMINI_MODEL,
        "endpoints": {
            "websocket": "/ws/live",
            "models": "/models",
            "live_models": "/models/live",
            "skills": "/skills",
        },
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "gemini_ready": bool(client),
        "active_model": GEMINI_MODEL,
    }


@app.get("/skills")
async def get_skills():
    """List all available AI skill prompts."""
    return {
        "total": len(list_skills()),
        "skills": list_skills(),
    }


@app.get("/skills/{skill_key}")
async def get_skill_prompt(skill_key: str):
    """Get the full system prompt for a specific skill."""
    from config.prompts import PROMPTS

    if skill_key not in PROMPTS:
        return {
            "error": f"Skill '{skill_key}' not found.",
            "available": list(PROMPTS.keys()),
        }
    return {
        "skill": skill_key,
        "prompt": get_prompt(skill_key),
    }


@app.get("/models")
async def list_models():
    if not client:
        return {"error": "GEMINI_API_KEY not configured"}
    try:
        models = []
        for m in client.models.list():
            models.append(
                {
                    "name": m.name,
                    "display_name": getattr(m, "display_name", ""),
                    "supported_actions": getattr(m, "supported_actions", []),
                }
            )
        return {
            "total": len(models),
            "active_model": GEMINI_MODEL,
            "models": sorted(models, key=lambda x: x["name"]),
        }
    except Exception as e:
        return {"error": str(e)}


@app.get("/models/live")
async def list_live_models():
    if not client:
        return {"error": "GEMINI_API_KEY not configured"}
    try:
        live_models = []
        for m in client.models.list():
            actions = getattr(m, "supported_actions", []) or []
            action_strs = [str(a).lower() for a in actions]
            if any("bidi" in a or "live" in a for a in action_strs):
                live_models.append(
                    {
                        "name": m.name,
                        "display_name": getattr(m, "display_name", ""),
                        "supported_actions": actions,
                    }
                )
        return {
            "total": len(live_models),
            "active_model": GEMINI_MODEL,
            "live_models": sorted(live_models, key=lambda x: x["name"]),
        }
    except Exception as e:
        return {"error": str(e)}


@app.websocket("/ws/live")
async def live_endpoint(ws: WebSocket):
    await ws.accept()
    print("[BACKEND] Client connected to /ws/live")

    if not client:
        await ws.send_text(
            json.dumps(
                {
                    "type": "error",
                    "text": "GEMINI_API_KEY is missing. Please configure it in the backend .env file.",
                }
            )
        )
        await ws.close()
        return

    # Allow dynamic skill selection via query param: /ws/live?skill=coder
    skill = ws.query_params.get("skill", "default")
    live_config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=get_prompt(skill),
    )
    print(f"[BACKEND] Using skill: {skill}")

    try:
        async with client.aio.live.connect(
            model=GEMINI_MODEL,
            config=live_config,
        ) as live_session:
            print(f"[BACKEND] Connected to Gemini Live ({GEMINI_MODEL})")

            await ws.send_text(
                json.dumps(
                    {
                        "type": "system",
                        "text": f"Connected to Hephaestus AI [{skill} mode]. Camera feed active.",
                    }
                )
            )

            send_task = asyncio.create_task(ws_to_gemini(ws, live_session))
            recv_task = asyncio.create_task(gemini_to_ws(ws, live_session))
            await asyncio.gather(send_task, recv_task, return_exceptions=True)

    except WebSocketDisconnect:
        print("[BACKEND] Client disconnected")
    except ConnectionResetError:
        pass
    except Exception as e:
        err = str(e)
        if "10054" not in err:
            print(f"[BACKEND] Error: {err}")
            try:
                await ws.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "text": f"Backend error: {err}",
                        }
                    )
                )
            except Exception:
                pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
        print("[BACKEND] WebSocket connection closed")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=HOST,
        port=PORT,
        log_level=LOG_LEVEL.lower(),
        reload=False,
        ws_ping_interval=30,
        ws_ping_timeout=60,
    )

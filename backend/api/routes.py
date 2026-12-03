import asyncio
from datetime import datetime
from urllib.parse import unquote
import json
import re

from fastapi import BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

from api.auth import (
    COOKIE_NAME, login as login_account, logout as logout_account,
    public_account, require_account, require_admin, set_auth_cookie,
)
from db.database import database, get_state, insert_message, list_messages, new_id, now_iso, public_message, row_dict, update_state
from db.archive import archive_session_safe, RecordingConflict, recording_for_message, save_recording
from db.memory import (ensure_session_memory, finalize_session, get_session_memory,
                       load_participant_profile, load_task_memory, release_stale_session_memories)
from interview.agent import ENDINGS, extract_turn, initial_state, run_interview_turn
from interview.diagnostics import log_event, log_turn, logger
from interview.longitudinal import starter as longitudinal_starter
from interview.profile_agent import EXPERIENCE_DECLINED_NOTE, run_profile_turn, starter as profile_starter
from config import load_config
from llm.client import status as llm_status
from llm.terminology import prepare_text
from whisper.main import whisper as local_whisper
from whisper.terminology.turn_commands import split_turn_command


LANGUAGES = {"ja", "en", "de"}


def _lang(value) -> str:
    return value if value in LANGUAGES else "ja"


def _owned_session(session_id: str, account: dict) -> dict:
    with database() as connection:
        query = "SELECT * FROM interview_sessions WHERE id=?"
        args: tuple = (session_id,)
        if account["role"] != "admin":
            query += " AND account_id=?"
            args = (session_id, account["id"])
        session = row_dict(connection.execute(query, args).fetchone())
    if not session:
        raise HTTPException(404, "Session not found")
    return session


def _session_payload(session: dict) -> dict:
    with database() as connection:
        messages = list_messages(connection, session["id"])
        saved_state = get_state(connection, session["id"])
        memory = get_session_memory(connection, session["id"])
        archive = row_dict(connection.execute(
            "SELECT status, exported_at, last_error FROM interview_archives WHERE session_id=?", (session["id"],)
        ).fetchone())
    return {
        "session": session,
        "messages": [public_message(item) for item in messages],
        "state": saved_state["state"] if saved_state else initial_state(),
        "stateLabel": saved_state["stateLabel"] if saved_state else "running",
        "memory": memory,
        "archive": archive,
    }


def _touch_session(session_id: str, *, status: str | None = None, ended_at: str | None = None) -> None:
    with database() as connection:
        if status is None:
            connection.execute("UPDATE interview_sessions SET updated_at=? WHERE id=?", (now_iso(), session_id))
        else:
            connection.execute(
                "UPDATE interview_sessions SET status=?, ended_at=?, updated_at=? WHERE id=?",
                (status, ended_at, now_iso(), session_id),
            )


def _update_stagnation(session_id: str, count: int) -> None:
    with database() as connection:
        connection.execute(
            """INSERT INTO longitudinal_session_states (session_id, depth_stagnation_count, updated_at)
               VALUES (?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET
               depth_stagnation_count=excluded.depth_stagnation_count, updated_at=excluded.updated_at""",
            (session_id, count, now_iso()),
        )


def _stagnation(session_id: str) -> int:
    with database() as connection:
        row = connection.execute(
            "SELECT depth_stagnation_count FROM longitudinal_session_states WHERE session_id=?", (session_id,)
        ).fetchone()
        return int(row[0]) if row else 0


def _interview_mode(state: dict, account_id: str) -> str:
    # Keep the mode fixed when resuming or editing an existing interview.
    if state.get("interview_mode") in ("profile", "interview"):
        return state["interview_mode"]
    if any(note.startswith("初回プロフィール/") for note in state.get("persona_notes", [])):
        return "profile"
    with database() as connection:
        completed = connection.execute(
            """SELECT 1 FROM interview_sessions s JOIN interview_states i ON i.session_id=s.id
               WHERE s.account_id=? AND s.status='ended' AND i.state_label='end'
                 AND json_extract(i.state_json, '$.interview_mode')='profile'
                 AND json_extract(i.state_json, '$.profile_completed')=1 LIMIT 1""",
            (account_id,),
        ).fetchone()
    return "interview" if completed else "profile"


def _initial_interview_state(account_id: str, mode: str, *, exclude_session_id: str = "") -> dict:
    state = {**initial_state(), "interview_mode": mode}
    if mode == "profile":
        # Respect an explicit refusal across attempts, even if summarization failed.
        with database() as connection:
            declined = connection.execute(
                """SELECT 1 FROM interview_sessions s JOIN interview_states i ON i.session_id=s.id,
                     json_each(i.state_json, '$.persona_notes') note
                   WHERE s.account_id=? AND s.id!=? AND note.value=? LIMIT 1""",
                (account_id, exclude_session_id, EXPERIENCE_DECLINED_NOTE),
            ).fetchone()
        if declined:
            state["persona_notes"].append(EXPERIENCE_DECLINED_NOTE)
    return state


async def _run_turn(state: dict, content: str, history: list[dict], language: str, memory: dict, stalled: int = 0,
                    *, session_id: str = "") -> dict:
    state = {**state, "interview_mode": _interview_mode(state, memory["account_id"])}
    if state["interview_mode"] == "profile":
        return await run_profile_turn(state, content, history, language, memory["profile"],
                                      domain_knowledge=memory.get("domain_knowledge", []))
    # Identify the task from the current answer before retrieving past sessions.
    # Past answers must not contaminate extraction or the current session's scores.
    info = await extract_turn(content, state, history)
    active = state.get("deep_dive")
    target_work = (active["return_target_work"] if active else
                   info.get("target_work") or state.get("target_work"))
    relevant = {"profile": memory["profile"], "current_session_id": session_id, "sessions": []}
    if target_work:
        relevant = load_task_memory(memory["account_id"], target_work, exclude_session_id=session_id,
                                    profile=memory["profile"])
        log_event("memory_referenced", session_id, target_work=target_work, memory=relevant)
    relevant["domain_knowledge"] = memory.get("domain_knowledge", [])
    contextual_history = list(history)
    if stalled >= load_config("interview")["guidance"]["stagnation_turns"]:
        reminder = "今の質問方針に沿い、既に答えた内容や理由を聞き直さない。"
        log_event("stagnation_guidance", session_id, depth_stagnation_count=stalled,
                  guidance=reminder)
        contextual_history.insert(0, {
            "context": True,
            "role": "system",
            "content": "【補足】" + reminder,
        })
    return await run_interview_turn(state, content, contextual_history, language,
                                    extracted=info, task_memory=relevant)


async def _process_message(session: dict, body: dict, background_tasks: BackgroundTasks) -> dict:
    if session["status"] == "ended":
        raise HTTPException(409, "Session has ended")
    content = prepare_text(str(body.get("maskedText") or ""))["maskedText"].strip()
    if not content:
        raise HTTPException(400, "maskedText is required")
    mode = "voice" if body.get("inputMode") == "voice" else "text"
    recording_id = str(body.get("recordingId") or "")
    duplicate = False
    with database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute("SELECT status FROM interview_sessions WHERE id=?", (session["id"],)).fetchone()
        if current["status"] == "ended":
            raise HTTPException(409, "Session has ended")
        saved = get_state(connection, session["id"])
        state = saved["state"] if saved else initial_state()
        recording = None
        if recording_id:
            if mode != "voice":
                raise HTTPException(400, "Recording requires voice input")
            try:
                recording = recording_for_message(connection, session["id"], recording_id)
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
            duplicate = recording["message_id"] is not None
        if not duplicate:
            message_id = insert_message(connection, session["id"], "user", content, mode, session["language"])
            if recording:
                connection.execute("UPDATE interview_recordings SET message_id=? WHERE id=?", (message_id, recording_id))
        history = list_messages(connection, session["id"])
    if duplicate:
        return _session_payload(session)
    memory = load_participant_profile(session["account_id"])
    stalled = _stagnation(session["id"])
    before_depth = state.get("task_depth", 0)
    result = await _run_turn(state, content, history, session["language"], memory, stalled, session_id=session["id"])
    next_stalled = stalled + 1 if result["state"].get("task_depth", 0) == before_depth else 0
    _update_stagnation(session["id"], next_stalled)
    with database() as connection:
        insert_message(connection, session["id"], "system", result["text"], "system", session["language"], {
            "extracted": result.get("extracted"), "guide": result.get("guide"),
            "stateSnapshot": result["state"], "depthStagnationCount": next_stalled,
        })
        update_state(connection, session["id"], result["state"], result["stateLabel"])
        stamp = now_iso()
        if result["stateLabel"] == "end":
            connection.execute(
                "UPDATE interview_sessions SET status='ended', ended_at=?, updated_at=? WHERE id=?",
                (stamp, stamp, session["id"]),
            )
        else:
            connection.execute("UPDATE interview_sessions SET updated_at=? WHERE id=?", (stamp, session["id"]))
    log_turn(session["id"], result, depth_stagnation_count=next_stalled)
    if result["stateLabel"] == "end":
        await asyncio.to_thread(archive_session_safe, session["id"])
        with database() as connection:
            messages = list_messages(connection, session["id"])
        ensure_session_memory(session["account_id"], session["id"], messages)
        background_tasks.add_task(_finalize_session_safe, session)
    updated = {**session, "status": "ended" if result["stateLabel"] == "end" else session["status"]}
    return _session_payload(updated)


async def _finalize_session_safe(session: dict) -> None:
    try:
        with database() as connection:
            messages = list_messages(connection, session["id"])
        await finalize_session(session["account_id"], session["id"], session["language"], messages)
    except Exception:
        logger.exception("[interview] session_id=%s Failed to finalize session memory", session["id"])
        # The verbatim record was saved before scheduling this task. Release
        # the pending state even if an unexpected summarization error escapes.
        with database() as connection:
            connection.execute(
                "UPDATE session_memory_jobs SET status='fallback', updated_at=? WHERE session_id=? AND status='pending'",
                (now_iso(), session["id"]),
            )


async def _replay_after_edit(session: dict, message_id: str, content: str) -> dict:
    with database() as connection:
        rows = list_messages(connection, session["id"])
        saved = get_state(connection, session["id"])
    mode = _interview_mode(saved["state"] if saved else initial_state(), session["account_id"])
    edit_index = next((i for i, row in enumerate(rows) if row["id"] == message_id and row["role"] == "user"), -1)
    if edit_index < 0:
        raise HTTPException(404, "Editable user message not found")
    retained = rows[:edit_index]
    user_turns = [row for row in retained if row["role"] == "user"] + [{**rows[edit_index], "content": content}]
    opening = next((row for row in retained if row["role"] == "system"), None)
    with database() as connection:
        connection.execute("DELETE FROM messages WHERE session_id=?", (session["id"],))
        connection.execute("DELETE FROM interview_states WHERE session_id=?", (session["id"],))
        state = _initial_interview_state(session["account_id"], mode, exclude_session_id=session["id"])
        if opening:
            insert_message(connection, session["id"], "system", opening["content"], "system", session["language"])
    memory = load_participant_profile(session["account_id"])
    for turn in user_turns:
        with database() as connection:
            insert_message(connection, session["id"], "user", turn["content"], turn["input_mode"], session["language"])
            history = list_messages(connection, session["id"])
        result = await _run_turn(state, turn["content"], history, session["language"], memory, session_id=session["id"])
        state = result["state"]
        with database() as connection:
            insert_message(connection, session["id"], "system", result["text"], "system", session["language"], {
                "extracted": result.get("extracted"), "guide": result.get("guide"), "stateSnapshot": state,
            })
        log_turn(session["id"], result, replay=True)
    with database() as connection:
        update_state(connection, session["id"], state, "running")
        connection.execute(
            "UPDATE interview_sessions SET status='running', ended_at=NULL, updated_at=? WHERE id=?",
            (now_iso(), session["id"]),
        )
    return _session_payload({**session, "status": "running", "ended_at": None})


async def status():
    return llm_status()


async def mask_text(body: dict, account: dict = Depends(require_account)):
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(400, "text is required")
    return prepare_text(text)


async def local_transcribe(file: UploadFile = File(...), language: str = Form("ja"),
                           account: dict = Depends(require_account)):
    content = await file.read()
    if not content:
        raise HTTPException(400, "Audio file is empty")
    try:
        raw_text = await asyncio.to_thread(
            local_whisper.transcribe, content, file.filename or "audio.webm", language
        )
    except Exception as error:
        raise HTTPException(502, str(error)) from error
    return {"rawText": raw_text, **prepare_text(raw_text)}


async def auth_login(request: Request, body: dict):
    account_id = str(body.get("id") or body.get("qrToken") or "")
    prefix = "audiointerview://login?id="
    if account_id.startswith(prefix):
        account_id = account_id[len(prefix):]
    account_id = unquote(account_id)
    if not account_id:
        raise HTTPException(400, "ID is required")
    account, token = login_account(account_id, body.get("password"))
    response = JSONResponse({"account": account, "token": token})
    set_auth_cookie(response, request, token)
    return response


async def auth_logout(request: Request):
    logout_account(request.cookies.get(COOKIE_NAME))
    response = JSONResponse({"ok": True})
    set_auth_cookie(response, request, "", clear=True)
    return response


async def acknowledge_manual(account: dict = Depends(require_account)):
    with database() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO manual_acknowledgements (account_id, acknowledged_at) VALUES (?, ?)",
            (account["id"], now_iso()),
        )
    return {"account": public_account(account)}


async def me(account: dict = Depends(require_account)):
    return {"account": public_account(account)}


async def change_password(request: Request, body: dict, account: dict = Depends(require_admin)):
    password = str(body.get("password") or "")
    if len(password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    from api.auth import hash_password
    salt = new_id("salt")
    with database() as connection:
        connection.execute(
            "UPDATE accounts SET password_hash=?, password_salt=?, updated_at=? WHERE id=?",
            (hash_password(password, salt), salt, now_iso(), account["id"]),
        )
    return {"ok": True}


async def sessions(account: dict = Depends(require_account)):
    release_stale_session_memories()
    with database() as connection:
        query = """SELECT s.*, j.status AS memory_status FROM interview_sessions s
                   LEFT JOIN session_memory_jobs j ON j.session_id=s.id"""
        if account["role"] == "admin":
            rows = connection.execute(query + " ORDER BY s.updated_at DESC").fetchall()
        else:
            rows = connection.execute(
                query + " WHERE s.account_id=? ORDER BY s.updated_at DESC", (account["id"],)
            ).fetchall()
    return {"sessions": [dict(row) for row in rows]}


def _require_memory_complete(account_id: str) -> None:
    release_stale_session_memories()
    with database() as connection:
        pending = connection.execute(
            """SELECT 1 FROM interview_sessions s JOIN session_memory_jobs j ON j.session_id=s.id
               WHERE s.account_id=? AND s.status='ended' AND j.status='pending' LIMIT 1""",
            (account_id,),
        ).fetchone()
    if pending:
        raise HTTPException(409, "インタビューの内容を記録しています。完了するまでお待ちください")


async def create_session(body: dict, account: dict = Depends(require_account)):
    _require_memory_complete(account["id"])
    language = _lang(body.get("language"))
    session_id = new_id("interview")
    title = str(body.get("title") or "").strip() or f"Interview {datetime.now().strftime('%Y/%m/%d')}"
    stamp = now_iso()
    with database() as connection:
        connection.execute(
            """INSERT INTO interview_sessions (id, account_id, title, language, status, started_at, updated_at)
               VALUES (?, ?, ?, ?, 'running', ?, ?)""",
            (session_id, account["id"], title, language, stamp, stamp),
        )
        session = row_dict(connection.execute("SELECT * FROM interview_sessions WHERE id=?", (session_id,)).fetchone())
    return _session_payload(session)


async def get_session(session_id: str, account: dict = Depends(require_account)):
    session = _owned_session(session_id, account)
    release_stale_session_memories()
    return _session_payload(session)


async def start_session(session_id: str, account: dict = Depends(require_account)):
    session = _owned_session(session_id, account)
    with database() as connection:
        existing = list_messages(connection, session_id)
    if not existing:
        _require_memory_complete(session["account_id"])
        memory = load_participant_profile(session["account_id"])
        state = _initial_interview_state(session["account_id"], _interview_mode({}, session["account_id"]))
        opening = (
            await profile_starter(session["language"], domain_knowledge=memory.get("domain_knowledge", []))
            if state["interview_mode"] == "profile"
            else await longitudinal_starter(session["language"], memory["session_count"], memory["profile"],
                                            domain_knowledge=memory.get("domain_knowledge", []))
        )
        with database() as connection:
            insert_message(connection, session_id, "system", opening, "system", session["language"],
                            {"stateSnapshot": state})
            update_state(connection, session_id, state, "running")
        _update_stagnation(session_id, 0)
        log_event("session_started", session_id,
                  mode=state["interview_mode"],
                  state=state, memory=memory, opening=opening)
    return _session_payload(session)


async def send_message(session_id: str, body: dict, background_tasks: BackgroundTasks,
                       account: dict = Depends(require_account)):
    session = _owned_session(session_id, account)
    if session["status"] == "ended":
        raise HTTPException(409, "Session has ended")
    content = str(body.get("maskedText") or "").strip()
    if body.get("editMessageId"):
        return await _replay_after_edit(session, str(body["editMessageId"]), prepare_text(content)["maskedText"])
    return await _process_message(session, body, background_tasks)


async def end_session(session_id: str, background_tasks: BackgroundTasks,
                      account: dict = Depends(require_account)):
    session = _owned_session(session_id, account)
    if session["status"] != "ended":
        with database() as connection:
            insert_message(connection, session_id, "system", ENDINGS[session["language"]], "system", session["language"])
            saved = get_state(connection, session_id)
            state = {**(saved["state"] if saved else initial_state()), "profile_completed": False}
            if state.get("interview_mode") == "profile":
                state["profile_end_reason"] = "manual"
            update_state(connection, session_id, state, "end")
            stamp = now_iso()
            connection.execute(
                "UPDATE interview_sessions SET status='ended', ended_at=?, updated_at=? WHERE id=?",
                (stamp, stamp, session_id),
            )
        await asyncio.to_thread(archive_session_safe, session_id)
        background_tasks.add_task(_finalize_session_safe, session)
        with database() as connection:
            messages = list_messages(connection, session_id)
        ensure_session_memory(session["account_id"], session_id, messages)
        log_event("session_ended", session_id, reason="manual",
                  state=state)
    else:
        await asyncio.to_thread(archive_session_safe, session_id)
    return _session_payload({**session, "status": "ended", "ended_at": now_iso()})


async def speech_transcribe(request: Request, account: dict = Depends(require_account)):
    async with request.form() as form:
        upload = form.get("file") or form.get("audio")
        if not isinstance(upload, StarletteUploadFile):
            raise HTTPException(400, "Audio file is required")
        content = await upload.read()
        filename = upload.filename or "audio.webm"
        content_type = upload.content_type or "application/octet-stream"
        language = str(form.get("language") or "ja")
        session_id = str(form.get("sessionId") or "")
        recording_id = str(form.get("recordingId") or "")
    if not content:
        raise HTTPException(400, "Audio file is empty")
    recording = {}
    if session_id or recording_id:
        if not session_id or not recording_id:
            raise HTTPException(400, "sessionId and recordingId are both required")
        _owned_session(session_id, account)
        try:
            recording = await asyncio.to_thread(
                save_recording, session_id, recording_id, content, filename, content_type
            )
        except RecordingConflict as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
    try:
        raw_text = await asyncio.to_thread(local_whisper.transcribe, content, filename, language)
    except Exception as error:
        raise HTTPException(502, str(error)) from error
    # Keep the original transcript for diagnostics and the stop command out of the answer.
    answer, end_of_turn = split_turn_command(raw_text)
    normalized = prepare_text(answer)
    return {"rawText": raw_text, **normalized, "endOfTurn": end_of_turn, **recording}


async def admin_accounts(account: dict = Depends(require_admin)):
    with database() as connection:
        rows = connection.execute(
            "SELECT id, role, display_name, is_active, created_at FROM accounts ORDER BY created_at DESC"
        ).fetchall()
    return {"accounts": [dict(row) for row in rows]}


async def create_operator(body: dict, account: dict = Depends(require_admin)):
    account_id = str(body.get("id") or "").strip() or new_id("operator")[:17]
    display_name = str(body.get("displayName") or "").strip() or account_id
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", account_id):
        raise HTTPException(400, "ID must be 3-40 letters, numbers, _ or -")
    try:
        with database() as connection:
            existing = row_dict(connection.execute(
                "SELECT id, role, is_active FROM accounts WHERE id=?", (account_id,)
            ).fetchone())
            if existing and existing["role"] != "operator":
                raise HTTPException(409, "That ID already exists")
            if existing and existing["is_active"]:
                raise HTTPException(409, "That ID already exists")
            if existing:
                connection.execute(
                    "UPDATE accounts SET display_name=?, is_active=1, updated_at=? WHERE id=?",
                    (display_name, now_iso(), account_id),
                )
            else:
                connection.execute(
                    "INSERT INTO accounts (id, role, display_name) VALUES (?, 'operator', ?)",
                    (account_id, display_name),
                )
    except Exception as error:
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(409, "That ID already exists") from error
    from urllib.parse import quote
    return {
        "account": {"id": account_id, "role": "operator", "displayName": display_name},
        "id": account_id, "qrToken": f"audiointerview://login?id={quote(account_id)}",
    }


async def deactivate_operator(account_id: str, account: dict = Depends(require_admin)):
    with database() as connection:
        cursor = connection.execute(
            "UPDATE accounts SET is_active=0, updated_at=? WHERE id=? AND role='operator' AND is_active=1",
            (now_iso(), account_id),
        )
        if not cursor.rowcount:
            raise HTTPException(404, "Account not found")
    return {"ok": True}


async def admin_histories(account: dict = Depends(require_admin)):
    with database() as connection:
        rows = connection.execute(
            """SELECT interview_sessions.*, accounts.display_name,
               (SELECT COUNT(*) FROM messages WHERE messages.session_id=interview_sessions.id) AS message_count
               FROM interview_sessions JOIN accounts ON accounts.id=interview_sessions.account_id
               ORDER BY interview_sessions.updated_at DESC"""
        ).fetchall()
    return {"histories": [dict(row) for row in rows]}

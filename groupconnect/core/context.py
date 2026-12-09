"""
Sliding Window Context & Message History Manager for GroupConnect.
Maintains in-memory deques for immediate recall, logs structured JSONL to disk monthly,
and rehydrates historical context upon restart.
"""

import collections
import datetime
import glob
import json
import logging
import os
import time
from typing import Any, Deque, Dict, List, Optional, Union

logger = logging.getLogger("groupconnect.context")


def format_sender(from_user: Dict[str, Any]) -> str:
    """Formats a user dictionary into a readable display name."""
    first_name = from_user.get("first_name", "")
    last_name = from_user.get("last_name", "")
    full_name = f"{first_name} {last_name}".strip() or "Unknown User"
    username = from_user.get("username")
    if username:
        return f"{full_name} (@{username})"
    return full_name


class ContextManager:
    """Manages chat buffer history, incremental delta tracking, disk logging, and warm restart rehydration."""

    def __init__(
        self,
        max_history_len: int = 30,
        chat_logs_dir: str = "./inbox/chat_logs",
        bot_username: str = "",
        session_idle_timeout_mins: int = 0,
        session_idle_reset_min_context_tokens: int = 0,
    ):
        self.max_history_len = max_history_len
        self.chat_logs_dir = os.path.abspath(chat_logs_dir)
        self.bot_username = bot_username
        # 0 disables idle expiry entirely (sessions live as long as the process).
        self.session_idle_timeout_mins = session_idle_timeout_mins
        # Only reset when the runtime context is already large enough that a cold
        # start beats re-reading it. Smaller sessions keep their prompt cache and
        # are never reset on idle. Measured in real conversation tokens (the size
        # the harness actually re-reads), never in single-turn prompt chars.
        self.session_idle_reset_min_context_tokens = session_idle_reset_min_context_tokens
        self._log_prefix = f"chat_{bot_username}_" if bot_username else "chat_"

        self.buffers: Dict[Union[int, str], Deque[Dict[str, Any]]] = {}
        self.sessions: Dict[Union[int, str], Dict[str, Any]] = {}

        os.makedirs(self.chat_logs_dir, exist_ok=True)
        self.rehydrate_all()

    def _rehydrate_buffer_from_disk(self, chat_id: Union[int, str]) -> Deque[Dict[str, Any]]:
        """Restores recent sliding window messages from persistent JSONL logs on disk."""
        buf = collections.deque(maxlen=self.max_history_len)
        try:
            pattern = os.path.join(self.chat_logs_dir, f"{self._log_prefix}{chat_id}_*.jsonl")
            matching_files = sorted(glob.glob(pattern), reverse=True)

            collected_lines: List[str] = []
            for file_path in matching_files:
                if len(collected_lines) >= self.max_history_len:
                    break
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        lines = [line.strip() for line in f if line.strip()]
                        needed = self.max_history_len - len(collected_lines)
                        collected_lines = lines[-needed:] + collected_lines
                except Exception as e:
                    logger.warning(f"Error reading chat log file {file_path}: {e}")

            for line in collected_lines:
                try:
                    item = json.loads(line)
                    buf.append(item)
                except Exception:
                    pass

            if buf:
                logger.info(f"Rehydrated {len(buf)} historical messages into sliding window for chat {chat_id}")
        except Exception as e:
            logger.warning(f"Failed to rehydrate chat buffer for {chat_id}: {e}")

        return buf

    def rehydrate_all(self) -> None:
        """Discovers and rehydrates all chat buffers found in chat_logs_dir upon startup."""
        try:
            pattern = os.path.join(self.chat_logs_dir, f"{self._log_prefix}*_*.jsonl")
            for fpath in glob.glob(pattern):
                fname = os.path.basename(fpath)
                # Filename format: {prefix}{chat_id}_{YYYY-MM}.jsonl
                if not fname.startswith(self._log_prefix) or not fname.endswith(".jsonl"):
                    continue
                stem = fname[len(self._log_prefix):-6]
                if "_" not in stem:
                    continue
                cid_str = stem.rsplit("_", 1)[0]
                try:
                    cid: Union[int, str] = int(cid_str)
                except ValueError:
                    cid = cid_str
                if cid not in self.buffers:
                    self.buffers[cid] = self._rehydrate_buffer_from_disk(cid)
        except Exception as e:
            logger.warning(f"Error rehydrating all chat buffers: {e}")

    def get_buffer(self, chat_id: Union[int, str]) -> Deque[Dict[str, Any]]:
        if chat_id not in self.buffers:
            self.buffers[chat_id] = self._rehydrate_buffer_from_disk(chat_id)
        return self.buffers[chat_id]

    def get_session(self, chat_id: Union[int, str]) -> Dict[str, Any]:
        now = time.time()
        sess = self.sessions.get(chat_id)

        if sess and self.session_idle_timeout_mins > 0:
            # last_active is touched by every inbound message, so it measures
            # "the group went quiet"; last_turn_at measures "this bot went quiet".
            idle_quiet = max(
                now - sess.get("last_active", now),
                now - sess.get("last_turn_at", sess.get("last_active", now)),
            )
            context_tokens = int(sess.get("context_tokens", 0))
            if (
                idle_quiet > self.session_idle_timeout_mins * 60
                and context_tokens >= self.session_idle_reset_min_context_tokens
            ):
                logger.info(
                    f"Session for chat {chat_id} expired after "
                    f"{self.session_idle_timeout_mins}m idle (context {context_tokens} tokens >= "
                    f"{self.session_idle_reset_min_context_tokens}); starting a fresh session."
                )
                sess = None

        if not sess:
            # Restore last bot reply AND last user message from rehydrated buffer.
            # last_input_msg_id must anchor on the last user (non-bot) message,
            # NOT the last bot reply — otherwise user messages that arrived
            # between the last input and the bot reply get silently filtered.
            last_bot_id = 0
            last_user_id = 0
            buf = self.get_buffer(chat_id)
            for item in reversed(buf):
                msg_id = item.get("msg_id")
                if not msg_id:
                    continue
                if item.get("is_bot"):
                    if not last_bot_id:
                        last_bot_id = msg_id
                else:
                    if not last_user_id:
                        last_user_id = msg_id
                if last_bot_id and last_user_id:
                    break

            sess = {
                "conversation_id": None,
                "last_active": now,
                "turns": 0,
                "last_bot_msg_id": last_bot_id,
                "last_input_msg_id": last_user_id,
                "last_turn_at": now,
                "context_tokens": 0,
            }
            self.sessions[chat_id] = sess
        return sess

    def reset_session(self, chat_id: Union[int, str]) -> None:
        now = time.time()
        self.sessions[chat_id] = {
            "conversation_id": None,
            "last_active": now,
            "turns": 0,
            "last_bot_msg_id": 0,
            "last_input_msg_id": 0,
            "last_turn_at": now,
            "context_tokens": 0,
        }
        if chat_id in self.buffers:
            self.buffers[chat_id].clear()

    def mark_turn_completed(self, chat_id: Union[int, str], context_tokens: int) -> None:
        """Records that this bot finished a turn and how large its runtime context now is.

        context_tokens is the size of the live conversation the harness holds
        (real usage when the adapter reports it, an estimate otherwise); it is
        only used to gate the idle reset, never sent anywhere.
        """
        sess = self.sessions.get(chat_id)
        if not sess:
            return
        now = time.time()
        sess["last_turn_at"] = now
        sess["last_active"] = now
        sess["context_tokens"] = max(0, int(context_tokens))

    def record_message(
        self,
        chat_id: Union[int, str],
        sender_name: str,
        text: str,
        msg_id: Union[int, str] = 0,
        is_bot_reply: bool = False,
        reply_preview: str = "",
        attachments: Optional[List[Dict[str, Any]]] = None,
        bot_username: str = "",
        reply_to_msg_id: Union[int, str] = 0,
        custom_cmd: bool = False
    ) -> Dict[str, Any]:
        buf = self.get_buffer(chat_id)
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        reply_info = f" [In reply to: \"{reply_preview}\"]" if reply_preview else ""
        item = {
            "time": now_str,
            "msg_id": msg_id,
            "sender": sender_name,
            "text": text,
            "reply_info": reply_info,
            "reply_to_msg_id": reply_to_msg_id or 0,
            "is_bot": is_bot_reply,
            "bot_username": bot_username,
            "custom_cmd": custom_cmd,
            "attachments": attachments or []
        }
        buf.append(item)

        # Every inbound message counts as activity for the idle-expiry clock.
        sess = self.sessions.get(chat_id)
        if sess:
            sess["last_active"] = time.time()

        # Append to monthly JSONL file
        try:
            month_str = datetime.datetime.now().strftime("%Y-%m")
            log_file = os.path.join(self.chat_logs_dir, f"{self._log_prefix}{chat_id}_{month_str}.jsonl")
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.warning(f"Failed to persist chat log: {e}")

        return item

    def build_group_context(
        self,
        chat_id: Union[int, str],
        since_msg_id: Union[int, str] = 0,
        exclude_msg_id: Union[int, str] = 0,
        skip_bot_username: str = "",
        pending_msg_ids: Optional[set] = None
    ) -> str:
        """
        Builds the context string from buffer.
        If since_msg_id > 0, returns only incremental messages after that message ID.
        If exclude_msg_id > 0, excludes that specific message ID from the output.
        If skip_bot_username is set, excludes only that bot's own reply messages
        from the output (partner bot messages are preserved).
        Own custom-command receipts (custom_cmd=True) are exempt from the skip:
        they are engine-level execution results the agent session never saw, and
        must stay visible in the issuing bot's own window.
        If pending_msg_ids is provided, those entries are prefixed with ⏳ so
        the agent can identify coalesced pending instructions inline, without
        duplicating them in a separate prompt section.
        """
        buf = self.get_buffer(chat_id)
        if not buf:
            return ""

        pending_set = {str(x) for x in pending_msg_ids} if pending_msg_ids else set()

        lines = []
        for item in buf:
            msg_id = item.get("msg_id", 0)
            if (
                skip_bot_username
                and item.get("is_bot")
                and item.get("bot_username") == skip_bot_username
                and not item.get("custom_cmd")
            ):
                continue
            if exclude_msg_id and str(msg_id) == str(exclude_msg_id):
                continue
            if since_msg_id:
                try:
                    if int(msg_id) <= int(since_msg_id):
                        continue
                except (ValueError, TypeError):
                    if str(msg_id) == str(since_msg_id):
                        continue

            text = item.get("text", "")
            attachments = item.get("attachments") or []
            if attachments:
                att_parts = []
                for a in attachments:
                    a_path = a.get("path") or a.get("name") or "file"
                    a_type = a.get("type", "file").capitalize()
                    if a_path not in text:
                        att_parts.append(f"[{a_type} Attachment: {a_path}]")
                if att_parts:
                    if text in ("[Photo Attachment]", "[Voice Audio Attachment]", "[Document Attachment]"):
                        text = " ".join(att_parts)
                    else:
                        text = f"{text} {' '.join(att_parts)}"

            line = f"[{item['time']}] {item['sender']}{item['reply_info']}: {text}".strip()
            if str(msg_id) in pending_set:
                line = f"⏳ {line}"
            lines.append(line)

        return "\n".join(lines)

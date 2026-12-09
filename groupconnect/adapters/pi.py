"""
Pi Coding Agent Harness Adapter.
Connects to the `pi` CLI (badlogic pi-coding-agent) via headless `--print` mode
with `--mode json` event-stream parsing and `--session` resumption.
"""

import asyncio
import json
import logging
import os
import signal
from typing import Any, Dict, List, Optional, Tuple

from groupconnect.adapters.base import BaseAgentAdapter, register_adapter

logger = logging.getLogger("groupconnect.adapter.pi")


@register_adapter(name="pi", display_name="Pi Coding Agent (pi)", aliases=["pi-agent", "pica"])
class PiAdapter(BaseAgentAdapter):
    def __init__(
        self,
        pi_bin: str = "pi",
        workspace_dir: str = "./workspace",
        model: Optional[str] = None,
        timeout_secs: int = 180
    ):
        self.pi_bin = pi_bin
        self.workspace_dir = os.path.abspath(workspace_dir)
        self.model = model
        self.timeout_secs = timeout_secs
        self.active_processes: Dict[int, Any] = {}
        # Real context size (tokens) pi reported on the last completed turn,
        # keyed by chat. Used by the idle-expiry guard rail.
        self._last_context_tokens: Dict[Optional[int], int] = {}
        # Chats whose in-flight worker was intentionally killed by terminate()
        # (e.g. /stop). Checked by execute_turn so the SIGKILL exit isn't
        # mistaken for a crash and pushed into chat as an error message.
        self._termination_requested: set = set()

    @staticmethod
    def _extract_assistant_text(message: Optional[Dict[str, Any]]) -> str:
        """Joins text blocks of a pi message content array (skips thinking blocks)."""
        if not message or message.get("role") != "assistant":
            return ""
        parts: List[str] = []
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                parts.append(str(block["text"]))
        return "\n".join(parts).strip()

    @staticmethod
    def _parse_stream(stdout_str: str) -> Tuple[Optional[str], str, int]:
        """Parses pi's JSONL event stream.

        Returns (session_id, final_assistant_text, context_tokens) where
        context_tokens is the total context size of the last assistant message
        (input + cacheRead + output), i.e. how big the live conversation is.
        """
        session_id: Optional[str] = None
        final_text = ""
        context_tokens = 0
        for line in stdout_str.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype == "session" and event.get("id"):
                session_id = str(event["id"])
            elif etype in ("message_end", "turn_end"):
                message = event.get("message") or {}
                usage = message.get("usage") or {}
                if message.get("role") == "assistant" and usage:
                    tokens = usage.get("totalTokens")
                    if not tokens:
                        tokens = sum(
                            int(usage.get(k) or 0)
                            for k in ("input", "output", "cacheRead", "cacheWrite")
                        )
                    if tokens:
                        context_tokens = int(tokens)
                # turn_end.message is the final message of the turn; message_end
                # fires for every completed message. Keeping the last assistant
                # text in stream order yields the final user-facing reply.
                text = PiAdapter._extract_assistant_text(message)
                if text:
                    final_text = text
        return session_id, final_text, context_tokens

    async def execute_turn(
        self,
        prompt: str,
        conversation_id: Optional[str] = None,
        chat_id: Optional[int] = None,
        attachments: Optional[List[Dict[str, Any]]] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        cmd = [self.pi_bin, "-p", "--mode", "json"]
        if self.model:
            cmd.extend(["--model", self.model])
        if conversation_id:
            cmd.extend(["--session", conversation_id])
        if attachments:
            for att in attachments:
                if att.get("type") == "photo" and att.get("path"):
                    # pi syntax: @path args are attached to the first prompt
                    # (text files are inlined, images are sent as image parts).
                    cmd.append(f"@{att['path']}")
        cmd.append(prompt)

        logger.info(f"[Pi] Spawning CLI runner for chat {chat_id}: {' '.join(cmd[:6])}...")
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self.workspace_dir,
                # supervisor-style daemons hand the gateway a pipe-backed stdin whose
                # write end never closes; pi -p waits for stdin EOF before starting,
                # so it hangs forever unless we give it a closed/devnull stdin.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True
            )
            if chat_id is not None:
                self.active_processes[chat_id] = proc

            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=float(self.timeout_secs)
            )
            stdout_str = stdout_bytes.decode("utf-8", errors="replace").strip()
            stderr_str = stderr_bytes.decode("utf-8", errors="replace").strip()

            # Intentional termination (/stop) killed this worker mid-run:
            # end the turn silently instead of reporting the kill as a crash.
            if chat_id is not None and chat_id in self._termination_requested:
                self._termination_requested.discard(chat_id)
                if proc.returncode != 0:
                    logger.info(f"[Pi] Stop requested for chat {chat_id}; worker terminated")
                    return None, conversation_id
                # Worker finished cleanly before /stop landed; fall through.

            if proc.returncode != 0:
                logger.error(f"[Pi] Exited with code {proc.returncode}. Stderr: {stderr_str}")
                return f"⚠️ Pi agent error (Code {proc.returncode}):\n```\n{stderr_str or stdout_str}\n```", conversation_id

            new_cid, response_text, context_tokens = self._parse_stream(stdout_str)
            if context_tokens:
                self._last_context_tokens[chat_id] = context_tokens
            if not new_cid:
                new_cid = conversation_id

            if not response_text:
                logger.error(
                    f"[Pi] No assistant text parsed for chat {chat_id}. "
                    f"Stderr tail: {stderr_str[-500:] or '(empty)'}"
                )
                return "⏳ 本轮任务执行超时，未产出结果。请重试，或把任务拆小一点分步来。", new_cid

            return response_text, new_cid

        except asyncio.TimeoutError:
            logger.error(f"[Pi] Execution timed out after {self.timeout_secs}s")
            if proc and proc.returncode is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
            return "⏳ Error: Generation timed out.", conversation_id

        except asyncio.CancelledError:
            logger.info(f"[Pi] Turn cancelled for chat {chat_id}")
            if proc and proc.returncode is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
            return None, conversation_id

        finally:
            if chat_id is not None and chat_id in self.active_processes:
                self.active_processes.pop(chat_id, None)

    def get_last_context_tokens(self, chat_id: Optional[int] = None) -> int:
        return int(self._last_context_tokens.get(chat_id, 0) or 0)

    def terminate(self, chat_id: int) -> None:
        proc = self.active_processes.get(chat_id)
        if proc and proc.returncode is None:
            # Flag BEFORE killing so execute_turn sees it after the process
            # exits. Only set when actually killing a live worker — a no-op
            # /stop must not poison the next turn.
            self._termination_requested.add(chat_id)
            logger.info(f"[Pi] Killing process group for chat {chat_id}")
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception as e:
                logger.warning(f"Error terminating pi for chat {chat_id}: {e}")
            self.active_processes.pop(chat_id, None)

    def close(self) -> None:
        for cid, proc in list(self.active_processes.items()):
            if proc.returncode is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
        self.active_processes.clear()

import asyncio
import random
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Poll
from telegram.ext import ContextTypes

from bot_core.storage import BotStorage


IST = ZoneInfo("Asia/Kolkata")


def parse_ist_time_str(time_str: str) -> Optional[datetime]:
    raw = (time_str or "").strip().lower().replace(" ", "")
    formats = [
        "%I:%M%p",
        "%I:%M:%S%p",
        "%I%p",
        "%H:%M",
        "%H:%M:%S",
    ]
    now = datetime.now(IST)
    for fmt in formats:
        try:
            parsed = datetime.strptime(raw, fmt)
            candidate = now.replace(
                hour=parsed.hour,
                minute=parsed.minute,
                second=parsed.second,
                microsecond=0,
            )
            if candidate <= now:
                candidate = candidate + timedelta(days=1)
            return candidate
        except ValueError:
            continue
    return None


class QuizEngine:
    def __init__(self, storage: BotStorage):
        self.storage = storage
        self.active_sessions: Dict[str, Dict[str, Any]] = {}
        self.poll_registry: Dict[str, Dict[str, Any]] = {}
        self.next_button_tokens: Dict[str, str] = {}
        self.scheduled_tasks: Dict[str, asyncio.Task] = {}

    def _prepare_questions(self, questions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        prepared = [dict(q, options=list(q["options"])) for q in questions]
        if self.storage.state.get("shuffle", False):
            random.shuffle(prepared)
        return prepared

    def get_delay_for_mode(self, mode: str) -> float:
        st = self.storage.state
        if mode == "livequiz":
            return float(st.get("livequiz_delay", st.get("default_delay", 3.0)))
        if mode == "test":
            return float(st.get("test_delay", st.get("default_delay", 2.0)))
        return float(st.get("quiz_delay", st.get("default_delay", 3.0)))

    async def start_group_quiz(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        questions: List[Dict[str, Any]],
        mode: str = "quiz",
        title: str = "Quiz",
        result_chat_id: Optional[int] = None,
    ) -> str:
        session_key = f"group:{chat_id}"
        await self.stop_session(session_key)

        q_list = self._prepare_questions(questions)
        session = {
            "key": session_key,
            "mode": mode,
            "title": title,
            "chat_id": chat_id,
            "user_id": None,
            "result_chat_id": result_chat_id or chat_id,
            "questions": q_list,
            "index": 0,
            "paused": False,
            "skip_event": asyncio.Event(),
            "sent_message_ids": [],
            "scores": {},
            "finished": False,
            "task": None,
        }
        self.active_sessions[session_key] = session
        session["task"] = asyncio.create_task(self._run_group_loop(context, session))
        return session_key

    async def _run_group_loop(
        self, context: ContextTypes.DEFAULT_TYPE, session: Dict[str, Any]
    ) -> None:
        key = session["key"]
        chat_id = session["chat_id"]
        questions = session["questions"]
        total = len(questions)
        timer_sec = max(5, min(600, int(self.storage.state.get("timer_seconds", 15))))
        delay_sec = max(0.5, self.get_delay_for_mode(session["mode"]))

        try:
            for idx, q in enumerate(questions):
                if key not in self.active_sessions or session.get("finished"):
                    return
                session["index"] = idx
                while session.get("paused"):
                    await asyncio.sleep(0.5)
                    if key not in self.active_sessions or session.get("finished"):
                        return

                prefix = "🔴 LIVE" if session["mode"] == "livequiz" else "📝 QUIZ"
                q_header = f"{prefix} [{idx + 1}/{total}] Q{idx + 1}. {q['question']}"
                poll_q = q_header[:300]
                poll_opts = [str(o)[:100] for o in q["options"][:4]]
                expl = str(q.get("explanation", ""))[:200] or None

                sent_msg = await context.bot.send_poll(
                    chat_id=chat_id,
                    question=poll_q,
                    options=poll_opts,
                    type=Poll.QUIZ,
                    correct_option_id=int(q["correct_index"]),
                    explanation=expl,
                    open_period=timer_sec,
                    is_anonymous=False,
                )
                session["sent_message_ids"].append(sent_msg.message_id)
                if sent_msg.poll:
                    self.poll_registry[sent_msg.poll.id] = {
                        "session_key": key,
                        "q_index": idx,
                        "question": q,
                    }

                session["skip_event"].clear()
                wait_until = time.monotonic() + delay_sec
                while time.monotonic() < wait_until:
                    if key not in self.active_sessions or session.get("finished"):
                        return
                    if session["skip_event"].is_set():
                        session["skip_event"].clear()
                        break
                    remaining = min(0.25, max(0.0, wait_until - time.monotonic()))
                    await asyncio.sleep(remaining)

            await self._finish_group_session(context, session)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"⚠️ क्विज़ चलाते समय त्रुटि आई: {exc}",
                )
            except Exception:
                pass
        finally:
            if self.active_sessions.get(key) is session:
                self.active_sessions.pop(key, None)
            self.storage.cleanup_temp_files(max_age_seconds=120)

    async def _finish_group_session(
        self, context: ContextTypes.DEFAULT_TYPE, session: Dict[str, Any]
    ) -> None:
        if session.get("finished"):
            return
        session["finished"] = True
        dest_id = session.get("result_chat_id") or session["chat_id"]
        scores = session.get("scores", {})

        lines = [f"🏆 *रिज़ल्ट — {session.get('title', 'Quiz')}*"]
        if not scores:
            lines.append("अभी तक किसी प्रतिभागी का स्कोर दर्ज नहीं हुआ है।")
        else:
            ranked = sorted(
                scores.items(),
                key=lambda kv: (kv[1]["score"], kv[1]["correct"]),
                reverse=True,
            )
            for rank, (_, info) in enumerate(ranked[:20], start=1):
                lines.append(
                    f"{rank}. *{info['name']}* — `{info['score']}` अंक "
                    f"(✅ {info['correct']} | ❌ {info['wrong']})"
                )

        text_out = "\n".join(lines)
        try:
            await context.bot.send_message(
                chat_id=dest_id,
                text=text_out,
                parse_mode="Markdown",
            )
        except Exception:
            await context.bot.send_message(
                chat_id=dest_id,
                text=text_out.replace("*", "").replace("`", ""),
            )

    async def start_dm_test(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        dm_chat_id: int,
        user_id: int,
        user_name: str,
        questions: List[Dict[str, Any]],
        title: str = "DM Test",
        result_group_id: Optional[int] = None,
    ) -> str:
        session_key = f"dm:{dm_chat_id}:{user_id}"
        await self.stop_session(session_key)

        q_list = self._prepare_questions(questions)
        session = {
            "key": session_key,
            "mode": "test",
            "title": title,
            "chat_id": dm_chat_id,
            "user_id": user_id,
            "user_name": user_name,
            "result_group_id": result_group_id,
            "questions": q_list,
            "index": 0,
            "paused": False,
            "skip_event": asyncio.Event(),
            "sent_message_ids": [],
            "answers": {},
            "score": 0.0,
            "correct": 0,
            "wrong": 0,
            "finished": False,
            "task": None,
        }
        self.active_sessions[session_key] = session
        await self._send_dm_question(context, session, 0)
        return session_key

    def _build_dm_keyboard(self, session_key: str, is_last: bool) -> InlineKeyboardMarkup:
        token = uuid.uuid4().hex[:12]
        self.next_button_tokens[token] = session_key
        label = "Submit Test ✅" if is_last else "Next ➡️"
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(text=label, callback_data=f"dm_next:{token}")]]
        )

    async def _send_dm_question(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        session: Dict[str, Any],
        q_idx: int,
    ) -> None:
        questions = session["questions"]
        if q_idx >= len(questions):
            await self.submit_dm_test(context, session)
            return

        session["index"] = q_idx
        q = questions[q_idx]
        total = len(questions)
        is_last = (q_idx + 1) >= total
        timer_sec = max(5, min(600, int(self.storage.state.get("timer_seconds", 15))))

        q_text = f"🧪 TEST [{q_idx + 1}/{total}] Q{q_idx + 1}. {q['question']}"[:300]
        poll_opts = [str(o)[:100] for o in q["options"][:4]]
        expl = str(q.get("explanation", ""))[:200] or None
        markup = self._build_dm_keyboard(session["key"], is_last=is_last)

        sent_msg = await context.bot.send_poll(
            chat_id=session["chat_id"],
            question=q_text,
            options=poll_opts,
            type=Poll.QUIZ,
            correct_option_id=int(q["correct_index"]),
            explanation=expl,
            open_period=timer_sec,
            is_anonymous=False,
            reply_markup=markup,
        )
        session["sent_message_ids"].append(sent_msg.message_id)
        if sent_msg.poll:
            self.poll_registry[sent_msg.poll.id] = {
                "session_key": session["key"],
                "q_index": q_idx,
                "question": q,
                "poll_message_id": sent_msg.message_id,
            }

    async def handle_dm_next_click(
        self, context: ContextTypes.DEFAULT_TYPE, token: str, query_message: Any
    ) -> Tuple[bool, str]:
        session_key = self.next_button_tokens.pop(token, None)
        if not session_key or session_key not in self.active_sessions:
            try:
                if query_message:
                    await query_message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return False, "यह टेस्ट सत्र समाप्त या अपडेट हो चुका है।"

        session = self.active_sessions[session_key]
        if session.get("finished"):
            return False, "आपका टेस्ट पहले ही सबमिट हो चुका है।"

        try:
            if query_message:
                await query_message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        next_idx = int(session["index"]) + 1
        if next_idx >= len(session["questions"]):
            await self.submit_dm_test(context, session)
            return True, "टेस्ट सबमिट हो गया!"

        delay_sec = max(0.0, self.get_delay_for_mode("test"))
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)

        if session.get("finished") or session_key not in self.active_sessions:
            return True, "टेस्ट सबमिट हो गया!"

        await self._send_dm_question(context, session, next_idx)
        return True, "अगला प्रश्न आ गया।"

    async def submit_dm_test(
        self, context: ContextTypes.DEFAULT_TYPE, session: Dict[str, Any]
    ) -> None:
        if session.get("finished"):
            return
        session["finished"] = True
        key = session["key"]
        self.active_sessions.pop(key, None)

        dm_chat_id = session["chat_id"]
        user_id = session["user_id"]
        user_name = session.get("user_name", f"User {user_id}")
        score = session.get("score", 0.0)
        correct = session.get("correct", 0)
        wrong = session.get("wrong", 0)
        total = len(session.get("questions", []))

        sched_dt = self._find_next_result_time(dm_chat_id, session.get("result_group_id"))
        result_group_id = session.get("result_group_id") or self._default_result_target()

        summary_lines = [
            "आपका टेस्ट सबमिट हो गया है।",
            f"अंक: {score} | सही: {correct}/{total} | ग़लत: {wrong}",
        ]

        if sched_dt is not None:
            formatted_time = sched_dt.strftime("%I:%M %p IST")
            summary_lines.append(f"आपका रिज़ल्ट निर्धारित समय ({formatted_time}) पर ग्रुप में आ जाएगा।")
            self.scheduled_tasks[f"dm_res_{uuid.uuid4().hex[:8]}"] = asyncio.create_task(
                self._deliver_scheduled_dm_result(
                    context=context,
                    target_dt=sched_dt,
                    dest_chat_id=result_group_id,
                    user_name=user_name,
                    title=session.get("title", "DM Test"),
                    score=score,
                    correct=correct,
                    wrong=wrong,
                    total=total,
                )
            )
        else:
            summary_lines.append("आपका रिज़ल्ट ग्रुप में आ चुका है जाकर कृपया चेक कर लीजिए।")
            if result_group_id:
                try:
                    await context.bot.send_message(
                        chat_id=result_group_id,
                        text=(
                            f"📊 DM टेस्ट रिज़ल्ट ({session.get('title', 'Test')})\n"
                            f"प्रतिभागी: {user_name}\n"
                            f"अंक: {score} | सही: {correct}/{total} | ग़लत: {wrong}"
                        ),
                    )
                except Exception:
                    pass

        await context.bot.send_message(chat_id=dm_chat_id, text="\n".join(summary_lines))
        self.storage.cleanup_temp_files(max_age_seconds=120)

    def _default_result_target(self) -> Optional[int]:
        targets = self.storage.state.get("target_chats", {})
        for _, cid in targets.items():
            try:
                return int(cid)
            except Exception:
                continue
        return None

    def _find_next_result_time(
        self, dm_chat_id: int, result_group_id: Optional[int]
    ) -> Optional[datetime]:
        rt_map = self.storage.state.get("result_times", {})
        candidates: List[str] = []
        for k in [str(result_group_id or ""), str(dm_chat_id), "global"]:
            if k and k in rt_map and rt_map[k]:
                candidates.append(str(rt_map[k]))
        for t_str in candidates:
            dt = parse_ist_time_str(t_str)
            if dt is not None:
                return dt
        return None

    async def _deliver_scheduled_dm_result(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        target_dt: datetime,
        dest_chat_id: Optional[int],
        user_name: str,
        title: str,
        score: float,
        correct: int,
        wrong: int,
        total: int,
    ) -> None:
        try:
            wait_sec = max(0.0, (target_dt - datetime.now(IST)).total_seconds())
            await asyncio.sleep(wait_sec)
            if dest_chat_id:
                await context.bot.send_message(
                    chat_id=dest_chat_id,
                    text=(
                        f"🕒 निर्धारित रिज़ल्ट — {title}\n"
                        f"प्रतिभागी: {user_name}\n"
                        f"अंक: {score} | सही: {correct}/{total} | ग़लत: {wrong}"
                    ),
                )
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def handle_poll_answer(
        self, context: ContextTypes.DEFAULT_TYPE, poll_id: str, user: Any, option_ids: List[int]
    ) -> None:
        meta = self.poll_registry.get(poll_id)
        if not meta:
            return
        session_key = meta["session_key"]
        session = self.active_sessions.get(session_key)
        if not session or session.get("finished"):
            return

        q = meta["question"]
        chosen = option_ids[0] if option_ids else -1
        is_correct = (chosen == int(q["correct_index"]))
        neg = float(self.storage.state.get("neg_marking", 0.0))
        uid = int(user.id)
        uname = user.full_name or user.username or f"User {uid}"

        self.storage.record_answer(
            user_id=uid,
            user_name=uname,
            question_item=q,
            is_correct=is_correct,
            neg_marking=neg,
        )

        if session["mode"] == "test":
            q_num = meta["q_index"]
            if q_num not in session.get("answers", {}):
                session["answers"][q_num] = is_correct
                if is_correct:
                    session["correct"] = int(session.get("correct", 0)) + 1
                    session["score"] = round(float(session.get("score", 0.0)) + 1.0, 2)
                else:
                    session["wrong"] = int(session.get("wrong", 0)) + 1
                    session["score"] = round(float(session.get("score", 0.0)) - neg, 2)
        else:
            scores = session.setdefault("scores", {})
            entry = scores.setdefault(
                str(uid), {"name": uname, "score": 0.0, "correct": 0, "wrong": 0}
            )
            entry["name"] = uname
            if is_correct:
                entry["correct"] += 1
                entry["score"] = round(entry["score"] + 1.0, 2)
            else:
                entry["wrong"] += 1
                entry["score"] = round(entry["score"] - neg, 2)

    async def pause_session(self, chat_id: int) -> bool:
        s = self.active_sessions.get(f"group:{chat_id}")
        if s:
            s["paused"] = True
            return True
        return False

    async def resume_session(self, chat_id: int) -> bool:
        s = self.active_sessions.get(f"group:{chat_id}")
        if s:
            s["paused"] = False
            return True
        return False

    async def skip_question(self, chat_id: int) -> bool:
        s = self.active_sessions.get(f"group:{chat_id}")
        if s and s.get("skip_event"):
            s["skip_event"].set()
            return True
        return False

    async def stop_session(self, session_key: str) -> bool:
        s = self.active_sessions.pop(session_key, None)
        if not s:
            return False
        s["finished"] = True
        task = s.get("task")
        if task and not task.done():
            task.cancel()
        return True

    async def stop_group_and_result(
        self, context: ContextTypes.DEFAULT_TYPE, chat_id: int
    ) -> bool:
        key = f"group:{chat_id}"
        s = self.active_sessions.get(key)
        if not s:
            return False
        s["finished"] = True
        task = s.get("task")
        if task and not task.done():
            task.cancel()
        await self._finish_group_session(context, s)
        self.active_sessions.pop(key, None)
        return True

    def schedule_job(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        job_type: str,
        chat_id: int,
        target_dt: datetime,
        questions: Optional[List[Dict[str, Any]]] = None,
        title: str = "Scheduled Quiz",
    ) -> str:
        job_id = f"{job_type}_{chat_id}_{uuid.uuid4().hex[:6]}"
        record = {
            "id": job_id,
            "type": job_type,
            "chat_id": chat_id,
            "time_str": target_dt.strftime("%I:%M %p IST"),
            "timestamp": target_dt.timestamp(),
            "title": title,
        }
        sched_list = self.storage.state.setdefault("schedules", [])
        sched_list.append(record)
        self.storage.save()

        async def _worker() -> None:
            try:
                wait_sec = max(0.0, (target_dt - datetime.now(IST)).total_seconds())
                await asyncio.sleep(wait_sec)
                current_list = self.storage.state.get("schedules", [])
                self.storage.state["schedules"] = [
                    x for x in current_list if x.get("id") != job_id
                ]
                self.storage.save()

                if job_type in {"timequiz", "timelivequiz", "timetest"}:
                    mode = (
                        "livequiz"
                        if job_type == "timelivequiz"
                        else "test"
                        if job_type == "timetest"
                        else "quiz"
                    )
                    if questions:
                        await self.start_group_quiz(
                            context=context,
                            chat_id=chat_id,
                            questions=questions,
                            mode=mode,
                            title=title,
                        )
                    else:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=f"⏰ निर्धारित समय ({record['time_str']}) हो गया! कृपया प्रश्न फ़ाइल के रिप्लाई में /{mode} भेजें।",
                        )
            except asyncio.CancelledError:
                pass
            finally:
                self.scheduled_tasks.pop(job_id, None)

        self.scheduled_tasks[job_id] = asyncio.create_task(_worker())
        return job_id

    def cancel_schedules_for_chat(self, chat_id: int) -> int:
        sched_list = self.storage.state.get("schedules", [])
        remaining = []
        cancelled = 0
        for item in sched_list:
            if int(item.get("chat_id", 0)) == int(chat_id):
                cancelled += 1
                t = self.scheduled_tasks.pop(item.get("id", ""), None)
                if t and not t.done():
                    t.cancel()
            else:
                remaining.append(item)
        self.storage.state["schedules"] = remaining
        self.storage.save()
        return cancelled

import os
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PollAnswerHandler,
    filters,
)

from bot_core.engine import IST, QuizEngine, parse_ist_time_str
from bot_core.parser import parse_quiz_bytes
from bot_core.storage import BotStorage


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOSS_PHOTO_PATH = os.path.join(BASE_DIR, "assets", "boss.png")
WELCOME_PHOTO_PATH = os.path.join(BASE_DIR, "assets", "welcome.png")


def _format_duration_human(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return "स्थायी (Permanent)"
    if seconds < 60:
        return f"{seconds} सेकंड"
    if seconds < 3600:
        mins = seconds // 60
        rem = seconds % 60
        return f"{mins} मिनट {rem} सेकंड" if rem else f"{mins} मिनट"
    hrs = seconds // 3600
    rem_m = (seconds % 3600) // 60
    return f"{hrs} घंटे {rem_m} मिनट" if rem_m else f"{hrs} घंटे"


def _parse_duration_seconds(arg_str: str) -> Optional[int]:
    s = (arg_str or "").strip().lower()
    if not s:
        return None
    m = re.match(r"^(\d+)\s*([smhd])?$", s)
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2) or "m"
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return val * mult


class QuizBotHandlers:
    def __init__(self, storage: BotStorage, engine: QuizEngine):
        self.storage = storage
        self.engine = engine
        # token -> {"name": ..., "username": ..., "id": ...}
        self.member_info_tokens: Dict[str, Dict[str, Any]] = {}

    def _record_update_user(self, update: Update) -> None:
        chat = update.effective_chat
        user = update.effective_user
        if chat and user and not user.is_bot:
            self.storage.track_member(
                chat_id=chat.id,
                user_id=user.id,
                full_name=user.full_name or f"User {user.id}",
                username=user.username,
            )

    async def _is_group_admin_or_bot_admin(self, update: Update) -> bool:
        user = update.effective_user
        chat = update.effective_chat
        if not user or not chat:
            return False
        if self.storage.is_admin(user.id):
            return True
        if chat.type in {"group", "supergroup"}:
            try:
                member = await chat.get_member(user.id)
                return member.status in {"administrator", "creator"}
            except Exception:
                return False
        return False

    async def _resolve_target_user(
        self, update: Update, args: List[str]
    ) -> Optional[Any]:
        msg = update.effective_message
        if msg and msg.reply_to_message and msg.reply_to_message.from_user:
            return msg.reply_to_message.from_user
        if args:
            raw = args[0].strip()
            if raw.isdigit():
                try:
                    m = await update.effective_chat.get_member(int(raw))
                    if m and m.user:
                        return m.user
                except Exception:
                    pass
                return type("SimpleUser", (), {"id": int(raw), "full_name": f"User {raw}", "username": None})()
        return None

    async def _extract_questions_from_reply(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> List[Dict[str, Any]]:
        msg = update.effective_message
        reply = msg.reply_to_message if msg else None
        if not reply or not reply.document:
            return []
        doc = reply.document
        temp_path = os.path.join(self.storage.data_dir, f"tmp_{doc.file_unique_id}_{doc.file_name or 'quiz.txt'}")
        try:
            tg_file = await context.bot.get_file(doc.file_id)
            await tg_file.download_to_drive(custom_path=temp_path)
            with open(temp_path, "rb") as f:
                data = f.read()
            return parse_quiz_bytes(doc.file_name or "quiz.txt", data)
        except Exception:
            return []
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except Exception:
                pass

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        self.storage.cleanup_temp_files(max_age_seconds=120)
        msg = (
            "नमस्ते ◄═—💀 *Mr.Saɳsᴋᴀʀɪ* 🐲—►!\n"
            "Gyanshal Quiz Bot तैयार है। सभी कमांड्स देखने के लिए /help भेजें।"
        )
        await update.effective_message.reply_text(msg, parse_mode="Markdown")

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        user = update.effective_user
        uid = user.id if user else 0
        is_owner = self.storage.is_owner(uid)
        is_admin = self.storage.is_admin(uid)
        role_label = "ओनर (Owner)" if is_owner else ("एडमिन (Admin)" if is_admin else "सदस्य (Member)")

        common_cmds = (
            "📌 *सामान्य कमांड्स:*\n"
            "/start - बॉट शुरू करें\n"
            "/help - अपनी भूमिका के अनुसार कमांड्स देखें\n"
            "/boss - Boss और सहायता DM संपर्क देखें\n"
            "/members - सदस्यों की क्लिक करने योग्य सूची देखें\n"
            "/myscore - अपना स्कोर और ग़लत प्रश्न देखें\n"
            "/wrongonly - ग़लत प्रश्नों का अभ्यास देखें\n"
            "/id - अपनी या रिप्लाई यूज़र की ID देखें\n"
            "/leaderboard - लीडरबोर्ड देखें\n"
            "/test - पर्सनल DM में टेस्ट शुरू करें (फ़ाइल के Reply में)"
        )

        admin_cmds = (
            "\n\n⚙️ *क्विज़ और शेड्यूल कमांड्स:*\n"
            "/quiz - सामान्य क्विज़ तुरंत शुरू करें (फ़ाइल के Reply में)\n"
            "/livequiz - लाइव क्विज़ तुरंत शुरू करें (फ़ाइल के Reply में)\n"
            "/timequiz - /quiz का स्टार्ट टाइम सेट करें\n"
            "/timelivequiz - /livequiz का स्टार्ट टाइम सेट करें\n"
            "/timetest - /test का स्टार्ट टाइम सेट करें\n"
            "/result - रिज़ल्ट का समय सेट करें (जैसे 3:15pm या 1:12am)\n"
            "/schedules - सक्रिय शेड्यूल देखें\n"
            "/canceltime - शेड्यूल रद्द करें\n"
            "/delay - सामान्य डिले सेट करें (सेकंड में)\n"
            "/quizdelay - /quiz के लिए डिले सेट करें\n"
            "/livequizdelay - /livequiz के लिए डिले सेट करें\n"
            "/testdelay - /test के लिए डिले सेट करें\n"
            "/timer - टाइमर सेट करें (सेकंड में)\n"
            "/shuffle - प्रश्न शफ़ल ऑन/ऑफ़ करें\n"
            "/target - टारगेट चैट सेट करें\n"
            "/neg - नेगेटिव मार्किंग सेट करें\n"
            "/pause - क्विज़/टेस्ट रोकें\n"
            "/resume - रुका क्विज़/टेस्ट चलाएँ\n"
            "/skip - अगला प्रश्न तुरंत लाएँ\n"
            "/stop - क्विज़/टेस्ट रोककर रिज़ल्ट निकालें\n"
            "/delquiz - क्विज़ मैसेज हटाएँ\n"
            "/status - बॉट की स्थिति देखें\n"
            "/restart - सेशन रिफ़्रेश करें\n"
            "/setsavechannel - प्राइवेट चैनल ID सेट करें\n"
            "/save - फ़ाइल प्राइवेट चैनल में सेव करें व चैट से हटाएँ\n"
            "/qzplay - सेव क्विज़ नंबर चलाएँ\n"
            "/folderdelete - सेव क्विज़ हटाएँ\n"
            "/subfolder - सेव क्विज़ सूची देखें\n"
            "\n🛡️ *ग्रुप मॉडरेशन कमांड्स:*\n"
            "/mute - यूज़र को तय समय के लिए म्यूट करें\n"
            "/unmute - यूज़र को अनम्यूट करें\n"
            "/ban - यूज़र को बैन करें\n"
            "/kick - यूज़र को ग्रुप से निकालें\n"
            "/lockall - ग्रुप में मैसेज भेजना बंद करें\n"
            "/unlockall - ग्रुप में मैसेज भेजना चालू करें\n"
            "/welcome - ग्रुप का वेलकम मैसेज सेट करें\n"
            "/chat - बॉट से मैसेज भेजें (कमांड डिलीट)\n"
            "/reply - बॉट से रिप्लाई भेजें (कमांड डिलीट)"
        )

        owner_cmds = (
            "\n\n👑 *ओनर कमांड्स:*\n"
            "/admin - किसी के Reply में एडमिन बनाएँ\n"
            "/removeadmin - किसी के Reply में एडमिन हटाएँ"
        )

        text = f"🛡️ *भूमिका:* {role_label}\n\n{common_cmds}"
        if is_admin:
            text += admin_cmds
        if is_owner:
            text += owner_cmds

        await update.effective_message.reply_text(text, parse_mode="Markdown")

    async def cmd_boss(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        caption = (
            "Boss :- Sanskari Suraj\n"
            "Insta username :- @isurajsethh\n"
            "Telegram username :- @isurajsethh\n\n"
            "किसी भी प्रकार की समस्या, शिकायत या मदद के लिए यहाँ DM करें @Sanskari_DM_Bot"
        )
        if os.path.exists(BOSS_PHOTO_PATH) and os.path.getsize(BOSS_PHOTO_PATH) > 0:
            with open(BOSS_PHOTO_PATH, "rb") as photo:
                await update.effective_message.reply_photo(photo=photo, caption=caption)
        else:
            await update.effective_message.reply_text(caption)

    async def cmd_members(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        chat = update.effective_chat
        if not chat:
            return

        members = self.storage.get_chat_members(chat.id)
        if not members and update.effective_user:
            self.storage.track_member(
                chat_id=chat.id,
                user_id=update.effective_user.id,
                full_name=update.effective_user.full_name or f"User {update.effective_user.id}",
                username=update.effective_user.username,
            )
            members = self.storage.get_chat_members(chat.id)

        if not members:
            await update.effective_message.reply_text("इस चैट में अभी किसी सदस्य का रिकॉर्ड नहीं मिला है।")
            return

        # Keep token map bounded
        if len(self.member_info_tokens) > 1000:
            self.member_info_tokens.clear()

        keyboard_rows: List[List[InlineKeyboardButton]] = []
        link_lines: List[str] = ["👥 *सदस्यों की सूची (किसी नाम पर क्लिक करें):*"]

        for idx, m in enumerate(members[:30], start=1):
            m_id = int(m.get("id", 0))
            m_name = str(m.get("name") or f"User {m_id}").strip()
            m_uname = m.get("username")
            token = uuid.uuid4().hex[:10]
            self.member_info_tokens[token] = {
                "name": m_name,
                "username": f"@{m_uname}" if m_uname else "कोई username नहीं",
                "id": str(m_id),
            }
            link_lines.append(f"{idx}. [{m_name}](tg://user?id={m_id})")
            keyboard_rows.append(
                [InlineKeyboardButton(text=f"👤 {m_name}", callback_data=f"m_info:{token}")]
            )

        await update.effective_message.reply_text(
            "\n".join(link_lines),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard_rows),
        )

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        msg = update.effective_message
        target_user = (
            msg.reply_to_message.from_user
            if (msg and msg.reply_to_message and msg.reply_to_message.from_user)
            else update.effective_user
        )
        chat = update.effective_chat
        lines = [
            f"👤 उपयोगकर्ता का नाम: {target_user.full_name}",
            f"🆔 उपयोगकर्ता ID: `{target_user.id}`",
            f"💬 चैट ID: `{chat.id}`",
        ]
        if msg and msg.message_thread_id:
            lines.append(f"🧵 टॉपिक ID: `{msg.message_thread_id}`")
        await msg.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_myscore(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        us = self.storage.state.get("user_scores", {}).get(uid)
        wrong_list = self.storage.state.get("wrong_questions", {}).get(uid, [])
        if not us:
            await update.effective_message.reply_text("आपका अभी तक कोई स्कोर दर्ज नहीं है।")
            return
        lines = [
            f"📊 *आपका स्कोर — {us.get('name', 'User')}*",
            f"• कुल अंक: `{us.get('score', 0)}`",
            f"• सही उत्तर: `{us.get('correct', 0)}`",
            f"• ग़लत उत्तर: `{us.get('wrong', 0)}`",
            f"• सहेजे गए ग़लत प्रश्न: `{len(wrong_list)}` (अभ्यास के लिए /wrongonly भेजें)",
        ]
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_wrongonly(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        user = update.effective_user
        uid = str(user.id)
        wrong_list = list(self.storage.state.get("wrong_questions", {}).get(uid, []))
        if not wrong_list:
            await update.effective_message.reply_text("आपके पास अभ्यास के लिए कोई ग़लत प्रश्न नहीं बचा है।")
            return
        chat = update.effective_chat
        if chat.type == "private":
            await self.engine.start_dm_test(
                context=context,
                dm_chat_id=chat.id,
                user_id=user.id,
                user_name=user.full_name or "User",
                questions=wrong_list[-25:],
                title="ग़लत प्रश्नों का अभ्यास",
            )
            await update.effective_message.reply_text("ग़लत प्रश्नों का अभ्यास शुरू हो गया है!")
        else:
            await self.engine.start_group_quiz(
                context=context,
                chat_id=chat.id,
                questions=wrong_list[-25:],
                mode="quiz",
                title=f"{user.full_name} — ग़लत प्रश्न अभ्यास",
            )

    async def cmd_leaderboard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        lb = self.storage.state.get("leaderboard", {})
        if not lb:
            await update.effective_message.reply_text("लीडरबोर्ड अभी खाली है।")
            return
        ranked = sorted(
            lb.values(),
            key=lambda x: (float(x.get("score", 0)), int(x.get("correct", 0))),
            reverse=True,
        )
        lines = ["🏅 *टॉप लीडरबोर्ड*"]
        for idx, item in enumerate(ranked[:15], start=1):
            lines.append(
                f"{idx}. *{item.get('name', 'User')}* — `{item.get('score', 0)}` अंक "
                f"(✅ {item.get('correct', 0)} | ❌ {item.get('wrong', 0)})"
            )
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_quiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन या ओनर के लिए है।")
            return
        questions = await self._extract_questions_from_reply(update, context)
        if not questions:
            await update.effective_message.reply_text("कृपया किसी क्विज़ फ़ाइल (.txt या .json) के Reply में /quiz भेजें।")
            return
        target_id = self.storage.state.get("target_chats", {}).get(str(update.effective_chat.id))
        chat_id = int(target_id) if target_id else update.effective_chat.id
        await self.engine.start_group_quiz(
            context=context,
            chat_id=chat_id,
            questions=questions,
            mode="quiz",
            title="Gyanshal Quiz",
        )
        if chat_id != update.effective_chat.id:
            await update.effective_message.reply_text(f"क्विज़ टारगेट चैट (`{chat_id}`) में शुरू हो गया है।", parse_mode="Markdown")

    async def cmd_livequiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन या ओनर के लिए है।")
            return
        questions = await self._extract_questions_from_reply(update, context)
        if not questions:
            await update.effective_message.reply_text("कृपया किसी क्विज़ फ़ाइल (.txt या .json) के Reply में /livequiz भेजें।")
            return
        target_id = self.storage.state.get("target_chats", {}).get(str(update.effective_chat.id))
        chat_id = int(target_id) if target_id else update.effective_chat.id
        await self.engine.start_group_quiz(
            context=context,
            chat_id=chat_id,
            questions=questions,
            mode="livequiz",
            title="Gyanshal Live Quiz",
        )

    async def cmd_test(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        user = update.effective_user
        chat = update.effective_chat
        questions = await self._extract_questions_from_reply(update, context)
        if not questions:
            await update.effective_message.reply_text("कृपया किसी प्रश्न फ़ाइल (.txt या .json) के Reply में /test भेजें।")
            return
        source_group_id = chat.id if chat.type in {"group", "supergroup"} else None
        try:
            await self.engine.start_dm_test(
                context=context,
                dm_chat_id=user.id,
                user_id=user.id,
                user_name=user.full_name or user.username or f"User {user.id}",
                questions=questions,
                title="Gyanshal DM Test",
                result_group_id=source_group_id,
            )
            if chat.type != "private":
                await update.effective_message.reply_text(
                    f"{user.mention_html()} आपका टेस्ट आपके पर्सनल DM में शुरू कर दिया गया है।",
                    parse_mode="HTML",
                )
        except Exception:
            await update.effective_message.reply_text(
                "आपके पर्सनल DM में मैसेज भेजने के लिए पहले बॉट के DM में जाकर /start दबाएँ, फिर /test चलाएँ।"
            )

    async def _set_time_job(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, job_type: str
    ) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text(
                f"कृपया समय दें, जैसे: `/{job_type} 3:15pm` या `/{job_type} 21:30`",
                parse_mode="Markdown",
            )
            return
        dt = parse_ist_time_str(" ".join(context.args))
        if not dt:
            await update.effective_message.reply_text("अमान्य समय फ़ॉर्मेट। उदाहरण: `3:15pm`, `1:12am`, या `18:45`", parse_mode="Markdown")
            return
        questions = await self._extract_questions_from_reply(update, context)
        job_id = self.engine.schedule_job(
            context=context,
            job_type=job_type,
            chat_id=update.effective_chat.id,
            target_dt=dt,
            questions=questions if questions else None,
        )
        await update.effective_message.reply_text(
            f"✅ शेड्यूल सेट हो गया (`{job_id}`): *{dt.strftime('%I:%M %p IST')}*",
            parse_mode="Markdown",
        )

    async def cmd_timequiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_time_job(update, context, "timequiz")

    async def cmd_timelivequiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_time_job(update, context, "timelivequiz")

    async def cmd_timetest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_time_job(update, context, "timetest")

    async def cmd_result(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया रिज़ल्ट का समय दें, जैसे: `/result 3:15pm` या `/result 1:12am`", parse_mode="Markdown")
            return
        raw_t = " ".join(context.args).strip()
        dt = parse_ist_time_str(raw_t)
        if not dt:
            await update.effective_message.reply_text("अमान्य समय। उदाहरण: `3:15pm` या `1:12am`।", parse_mode="Markdown")
            return
        self.storage.state.setdefault("result_times", {})[str(update.effective_chat.id)] = raw_t
        self.storage.save()
        await update.effective_message.reply_text(
            f"✅ इस चैट के लिए रिज़ल्ट का समय *{dt.strftime('%I:%M %p IST')}* सेट कर दिया गया है।",
            parse_mode="Markdown",
        )

    async def cmd_schedules(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        scheds = self.storage.state.get("schedules", [])
        if not scheds:
            await update.effective_message.reply_text("कोई सक्रिय शेड्यूल नहीं है।")
            return
        lines = ["🗓️ *सक्रिय शेड्यूल:*"]
        for s in scheds:
            lines.append(f"• `{s.get('id')}` — *{s.get('type')}* | समय: `{s.get('time_str')}` | चैट: `{s.get('chat_id')}`")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_canceltime(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        count = self.engine.cancel_schedules_for_chat(update.effective_chat.id)
        await update.effective_message.reply_text(f"🗑️ इस चैट के `{count}` शेड्यूल रद्द कर दिए गए।", parse_mode="Markdown")

    async def _set_float_setting(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        key: str,
        label: str,
        min_val: float,
        max_val: float,
    ) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text(f"कृपया {label} का मान दें (उदाहरण: `3`)।")
            return
        try:
            val = float(context.args[0])
            if not (min_val <= val <= max_val):
                raise ValueError()
        except ValueError:
            await update.effective_message.reply_text(f"कृपया {min_val} से {max_val} के बीच सही संख्या दें।")
            return
        self.storage.state[key] = val
        self.storage.save()
        await update.effective_message.reply_text(f"✅ {label} `{val}` सेट कर दिया गया है।", parse_mode="Markdown")

    async def cmd_delay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया डिले सेकंड में दें, जैसे: `/delay 3`", parse_mode="Markdown")
            return
        try:
            val = float(context.args[0])
            if not (0.5 <= val <= 300):
                raise ValueError()
        except ValueError:
            await update.effective_message.reply_text("कृपया 0.5 से 300 सेकंड के बीच डिले दें।")
            return
        self.storage.state["default_delay"] = val
        self.storage.state["quiz_delay"] = val
        self.storage.state["livequiz_delay"] = val
        self.storage.save()
        await update.effective_message.reply_text(f"✅ सामान्य डिले `{val}` सेकंड सेट हो गया है।", parse_mode="Markdown")

    async def cmd_quizdelay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_float_setting(update, context, "quiz_delay", "/quiz डिले (सेकंड)", 0.5, 300.0)

    async def cmd_livequizdelay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_float_setting(update, context, "livequiz_delay", "/livequiz डिले (सेकंड)", 0.5, 300.0)

    async def cmd_testdelay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_float_setting(update, context, "test_delay", "/test डिले (सेकंड)", 0.0, 300.0)

    async def cmd_timer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args or not context.args[0].isdigit():
            await update.effective_message.reply_text("कृपया टाइमर सेकंड में दें, जैसे: `/timer 15`", parse_mode="Markdown")
            return
        sec = int(context.args[0])
        if not (5 <= sec <= 600):
            await update.effective_message.reply_text("टाइमर 5 से 600 सेकंड के बीच होना चाहिए।")
            return
        self.storage.state["timer_seconds"] = sec
        self.storage.save()
        await update.effective_message.reply_text(f"⏱️ प्रश्न टाइमर `{sec}` सेकंड सेट कर दिया गया है।", parse_mode="Markdown")

    async def cmd_shuffle(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        cur = bool(self.storage.state.get("shuffle", False))
        if context.args:
            arg = context.args[0].lower()
            if arg in {"on", "true", "1", "yes"}:
                cur = True
            elif arg in {"off", "false", "0", "no"}:
                cur = False
            else:
                cur = not cur
        else:
            cur = not cur
        self.storage.state["shuffle"] = cur
        self.storage.save()
        await update.effective_message.reply_text(
            f"🔀 प्रश्न शफ़ल अब *{'चालू (ON)' if cur else 'बंद (OFF)'}* है।",
            parse_mode="Markdown",
        )

    async def cmd_target(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            self.storage.state.setdefault("target_chats", {}).pop(str(update.effective_chat.id), None)
            self.storage.save()
            await update.effective_message.reply_text("🎯 टारगेट चैट रीसेट करके वर्तमान चैट कर दिया गया है।")
            return
        try:
            t_id = int(context.args[0].strip())
        except ValueError:
            await update.effective_message.reply_text("कृपया वैध चैट ID दें (जैसे `-1001234567890`)।", parse_mode="Markdown")
            return
        self.storage.state.setdefault("target_chats", {})[str(update.effective_chat.id)] = t_id
        self.storage.save()
        await update.effective_message.reply_text(f"🎯 टारगेट चैट ID `{t_id}` सेट हो गई है।", parse_mode="Markdown")

    async def cmd_neg(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_float_setting(update, context, "neg_marking", "नेगेटिव मार्किंग", 0.0, 10.0)

    async def cmd_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.pause_session(update.effective_chat.id)
        await update.effective_message.reply_text("⏸️ क्विज़ रोक दिया गया है।" if ok else "कोई सक्रिय क्विज़ नहीं चल रहा है।")

    async def cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.resume_session(update.effective_chat.id)
        await update.effective_message.reply_text("▶️ क्विज़ फिर से शुरू कर दिया गया है।" if ok else "कोई रुका हुआ क्विज़ नहीं मिला।")

    async def cmd_skip(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.skip_question(update.effective_chat.id)
        await update.effective_message.reply_text("⏭️ अगले प्रश्न पर जा रहे हैं..." if ok else "कोई सक्रिय क्विज़ नहीं चल रहा है।")

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.stop_group_and_result(context, update.effective_chat.id)
        await update.effective_message.reply_text(
            "🛑 क्विज़ रोककर रिज़ल्ट भेज दिया गया है।" if ok else "कोई सक्रिय क्विज़ नहीं चल रहा है।"
        )

    async def cmd_delquiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        s = self.engine.active_sessions.get(f"group:{update.effective_chat.id}")
        deleted = 0
        if s:
            for mid in list(s.get("sent_message_ids", [])):
                try:
                    await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=mid)
                    deleted += 1
                except Exception:
                    pass
        await update.effective_message.reply_text(f"🧹 `{deleted}` क्विज़ मैसेज हटा दिए गए।", parse_mode="Markdown")

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        st = self.storage.state
        cleaned = self.storage.cleanup_temp_files(max_age_seconds=120)
        msg = (
            "📡 *Gyanshal Quiz Bot स्थिति*\n"
            f"• सक्रिय सत्र: `{len(self.engine.active_sessions)}`\n"
            f"• सक्रिय शेड्यूल: `{len(st.get('schedules', []))}`\n"
            f"• टाइमर: `{st.get('timer_seconds', 15)}` सेकंड\n"
            f"• डिले (Quiz / Live / Test): `{st.get('quiz_delay', 3)}`s / `{st.get('livequiz_delay', 3)}`s / `{st.get('test_delay', 2)}`s\n"
            f"• शफ़ल: `{'ON' if st.get('shuffle') else 'OFF'}` | नेगेटिव मार्किंग: `{st.get('neg_marking', 0)}`\n"
            f"• अस्थायी फ़ाइल सफ़ाई: `{cleaned}` फ़ाइलें हटाई गईं"
        )
        await update.effective_message.reply_text(msg, parse_mode="Markdown")

    async def cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        for k in list(self.engine.active_sessions.keys()):
            await self.engine.stop_session(k)
        self.engine.poll_registry.clear()
        self.engine.next_button_tokens.clear()
        cleaned = self.storage.cleanup_temp_files(max_age_seconds=0)
        await update.effective_message.reply_text(
            f"🔄 सभी सक्रिय सेशन रीफ़्रेश हो गए और `{cleaned}` अस्थायी फ़ाइलें साफ़ कर दी गईं।",
            parse_mode="Markdown",
        )

    async def cmd_setsavechannel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया प्राइवेट चैनल ID दें, जैसे: `/setsavechannel -1001234567890`", parse_mode="Markdown")
            return
        try:
            ch_id = int(context.args[0])
        except ValueError:
            await update.effective_message.reply_text("कृपया वैध चैनल ID दें।")
            return
        self.storage.state.setdefault("save_channels", {})[str(update.effective_chat.id)] = ch_id
        self.storage.save()
        await update.effective_message.reply_text(f"💾 प्राइवेट सेव चैनल ID `{ch_id}` सेट हो गई है।", parse_mode="Markdown")

    async def cmd_save(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        msg = update.effective_message
        reply = msg.reply_to_message if msg else None
        if not reply or not reply.document:
            await update.effective_message.reply_text("कृपया किसी क्विज़ फ़ाइल के Reply में `/save [नाम]` भेजें।", parse_mode="Markdown")
            return
        doc = reply.document
        temp_path = os.path.join(self.storage.data_dir, f"save_{doc.file_unique_id}_{doc.file_name or 'quiz.txt'}")
        try:
            tg_file = await context.bot.get_file(doc.file_id)
            await tg_file.download_to_drive(custom_path=temp_path)
            with open(temp_path, "rb") as f:
                raw_bytes = f.read()
            questions = parse_quiz_bytes(doc.file_name or "quiz.txt", raw_bytes)
            if not questions:
                await update.effective_message.reply_text("फ़ाइल से प्रश्न नहीं पढ़े जा सके।")
                return
            folders = self.storage.state.setdefault("saved_folders", {})
            next_num = str(len(folders) + 1)
            custom_title = " ".join(context.args).strip() if context.args else (doc.file_name or f"Quiz {next_num}")
            folders[next_num] = {"title": custom_title, "questions": questions}
            self.storage.save()
            save_ch = self.storage.state.get("save_channels", {}).get(str(update.effective_chat.id))
            if save_ch:
                try:
                    await context.bot.forward_message(
                        chat_id=int(save_ch),
                        from_chat_id=update.effective_chat.id,
                        message_id=reply.message_id,
                    )
                except Exception:
                    pass
            try:
                await reply.delete()
            except Exception:
                pass
            try:
                await msg.delete()
            except Exception:
                pass
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"✅ क्विज़ #{next_num} (*{custom_title}*, `{len(questions)}` प्रश्न) सेव हो गया और चैट फ़ाइल हटा दी गई।",
                parse_mode="Markdown",
            )
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except Exception:
                pass

    async def cmd_qzplay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया सेव क्विज़ नंबर दें, जैसे: `/qzplay 1`", parse_mode="Markdown")
            return
        num_key = context.args[0].strip()
        folder = self.storage.state.get("saved_folders", {}).get(num_key)
        if not folder:
            await update.effective_message.reply_text(f"क्विज़ नंबर `{num_key}` नहीं मिला। `/subfolder` से सूची देखें।", parse_mode="Markdown")
            return
        await self.engine.start_group_quiz(
            context=context,
            chat_id=update.effective_chat.id,
            questions=folder["questions"],
            mode="quiz",
            title=folder.get("title", f"Saved Quiz #{num_key}"),
        )

    async def cmd_subfolder(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        folders = self.storage.state.get("saved_folders", {})
        if not folders:
            await update.effective_message.reply_text("अभी कोई सेव क्विज़ मौजूद नहीं है।")
            return
        lines = ["📂 *सेव क्विज़ सूची:*"]
        for k, v in folders.items():
            lines.append(f"• `#{k}` — *{v.get('title', 'Quiz')}* (`{len(v.get('questions', []))}` प्रश्न)")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_folderdelete(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया हटाने के लिए क्विज़ नंबर दें, जैसे: `/folderdelete 1`", parse_mode="Markdown")
            return
        num_key = context.args[0].strip()
        folders = self.storage.state.setdefault("saved_folders", {})
        if num_key not in folders:
            await update.effective_message.reply_text(f"क्विज़ नंबर `{num_key}` नहीं मिला।", parse_mode="Markdown")
            return
        removed = folders.pop(num_key)
        self.storage.save()
        await update.effective_message.reply_text(f"🗑️ क्विज़ `#{num_key}` (*{removed.get('title')}*) हटा दिया गया।", parse_mode="Markdown")

    async def cmd_mute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को म्यूट करना है उसके मैसेज के Reply में `/mute [समय जैसे 10m]` भेजें।", parse_mode="Markdown")
            return
        dur_sec: Optional[int] = None
        if context.args:
            for a in context.args:
                parsed = _parse_duration_seconds(a)
                if parsed is not None:
                    dur_sec = parsed
                    break
        if dur_sec is None and update.effective_message.reply_to_message:
            dur_sec = 600
        until_dt = datetime.now(IST) + timedelta(seconds=dur_sec) if dur_sec else None
        perms = ChatPermissions(can_send_messages=False)
        try:
            await context.bot.restrict_chat_member(
                chat_id=update.effective_chat.id,
                user_id=int(target.id),
                permissions=perms,
                until_date=until_dt,
            )
            await update.effective_message.reply_text(
                f"🔇 *{target.full_name}* को म्यूट कर दिया गया है (अवधि: `{_format_duration_human(dur_sec)}`)।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"म्यूट करने में त्रुटि: {exc}")

    async def cmd_unmute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को अनम्यूट करना है उसके मैसेज के Reply में `/unmute` भेजें।", parse_mode="Markdown")
            return
        perms = ChatPermissions(
            can_send_messages=True,
            can_send_audios=True,
            can_send_documents=True,
            can_send_photos=True,
            can_send_videos=True,
            can_send_video_notes=True,
            can_send_voice_notes=True,
            can_send_polls=True,
            can_send_other_messages=True,
            can_add_web_page_previews=True,
        )
        try:
            await context.bot.restrict_chat_member(
                chat_id=update.effective_chat.id,
                user_id=int(target.id),
                permissions=perms,
            )
            await update.effective_message.reply_text(
                f"🔊 *{target.full_name}* को अनम्यूट कर दिया गया है।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"अनम्यूट करने में त्रुटि: {exc}")

    async def cmd_ban(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को बैन करना है उसके मैसेज के Reply में `/ban` भेजें।", parse_mode="Markdown")
            return
        try:
            await context.bot.ban_chat_member(chat_id=update.effective_chat.id, user_id=int(target.id))
            await update.effective_message.reply_text(
                f"⛔ *{target.full_name}* को ग्रुप से बैन कर दिया गया है।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"बैन करने में त्रुटि: {exc}")

    async def cmd_kick(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को बाहर निकालना है उसके मैसेज के Reply में `/kick` भेजें।", parse_mode="Markdown")
            return
        try:
            await context.bot.ban_chat_member(chat_id=update.effective_chat.id, user_id=int(target.id))
            await context.bot.unban_chat_member(chat_id=update.effective_chat.id, user_id=int(target.id))
            await update.effective_message.reply_text(
                f"👢 *{target.full_name}* को ग्रुप से बाहर निकाल दिया गया है।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"किक करने में त्रुटि: {exc}")

    async def cmd_lockall(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        try:
            await context.bot.set_chat_permissions(
                chat_id=update.effective_chat.id,
                permissions=ChatPermissions(can_send_messages=False),
            )
            await update.effective_message.reply_text("🔒 ग्रुप में सभी सदस्यों के लिए मैसेज भेजना बंद कर दिया गया है।")
        except Exception as exc:
            await update.effective_message.reply_text(f"लॉक करने में त्रुटि: {exc}")

    async def cmd_unlockall(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        try:
            await context.bot.set_chat_permissions(
                chat_id=update.effective_chat.id,
                permissions=ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                ),
            )
            await update.effective_message.reply_text("🔓 ग्रुप में मैसेज भेजना फिर से चालू कर दिया गया है।")
        except Exception as exc:
            await update.effective_message.reply_text(f"अनलॉक करने में त्रुटि: {exc}")

    async def cmd_welcome(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        text = " ".join(context.args or []).strip()
        if not text:
            await update.effective_message.reply_text(
                "कृपया वेलकम मैसेज लिखें, जैसे:\n`/welcome ग्रुप में आपका स्वागत है!`\n\n"
                "जब कोई नया यूज़र जुड़ेगा तो वेलकम फ़ोटो के नीचे उसका Name, Username, ID और आपका यह संदेश एक साथ आएगा।",
                parse_mode="Markdown",
            )
            return
        self.storage.state.setdefault("welcome_msgs", {})[str(update.effective_chat.id)] = text
        self.storage.save()
        await update.effective_message.reply_text("✅ वेलकम मैसेज सेव कर दिया गया है। नए सदस्य के जुड़ने पर फ़ोटो और विवरण के साथ यही संदेश आएगा।")

    async def greet_new_member(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        cm = update.chat_member
        if not cm:
            return
        old_status = cm.old_chat_member.status if cm.old_chat_member else ""
        new_status = cm.new_chat_member.status if cm.new_chat_member else ""
        if old_status in {"left", "kicked"} and new_status in {"member", "restricted"}:
            u = cm.new_chat_member.user
            if u and not u.is_bot:
                self.storage.track_member(
                    chat_id=cm.chat.id,
                    user_id=u.id,
                    full_name=u.full_name or f"User {u.id}",
                    username=u.username,
                )
            name_str = u.full_name or "सदस्य"
            username_str = f"@{u.username}" if u.username else "कोई username नहीं"
            uid_str = str(u.id)

            w_text = self.storage.state.get("welcome_msgs", {}).get(str(cm.chat.id), "").strip()
            custom_msg = (
                w_text.replace("{name}", name_str)
                .replace("{username}", username_str)
                .replace("{id}", uid_str)
                if w_text
                else ""
            )

            parts = [
                f"Name: {name_str}",
                f"Username: {username_str}",
                f"ID: {uid_str}",
            ]
            if custom_msg:
                parts.append("")
                parts.append(custom_msg)
            caption = "\n".join(parts)

            try:
                if os.path.exists(WELCOME_PHOTO_PATH) and os.path.getsize(WELCOME_PHOTO_PATH) > 0:
                    with open(WELCOME_PHOTO_PATH, "rb") as photo:
                        await context.bot.send_photo(chat_id=cm.chat.id, photo=photo, caption=caption)
                else:
                    await context.bot.send_message(chat_id=cm.chat.id, text=caption)
            except Exception:
                pass

    async def cmd_chat(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        text = " ".join(context.args or []).strip()
        if not text:
            await update.effective_message.reply_text("कृपया संदेश लिखें, जैसे: `/chat नमस्ते साथियों!`", parse_mode="Markdown")
            return
        msg = update.effective_message
        try:
            await msg.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            message_thread_id=msg.message_thread_id if msg else None,
        )

    async def cmd_reply(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        msg = update.effective_message
        reply_target = msg.reply_to_message if msg else None
        text = " ".join(context.args or []).strip()
        if not reply_target or not text:
            await update.effective_message.reply_text("कृपया किसी मैसेज के Reply में `/reply आपका संदेश` भेजें।", parse_mode="Markdown")
            return
        try:
            await msg.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            reply_to_message_id=reply_target.message_id,
            message_thread_id=msg.message_thread_id if msg else None,
        )

    async def cmd_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        user = update.effective_user
        if not user or not self.storage.is_owner(user.id):
            await update.effective_message.reply_text("यह कमांड केवल बॉट ओनर (Owner) के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिसे एडमिन बनाना है उसके मैसेज के Reply में `/admin` भेजें।", parse_mode="Markdown")
            return
        self.storage.add_admin(int(target.id))
        await update.effective_message.reply_text(
            f"👑 *{target.full_name}* (`{target.id}`) को बॉट एडमिन बना दिया गया है।",
            parse_mode="Markdown",
        )

    async def cmd_removeadmin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        user = update.effective_user
        if not user or not self.storage.is_owner(user.id):
            await update.effective_message.reply_text("यह कमांड केवल बॉट ओनर (Owner) के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिसे एडमिन से हटाना है उसके मैसेज के Reply में `/removeadmin` भेजें।", parse_mode="Markdown")
            return
        removed = self.storage.remove_admin(int(target.id))
        if removed:
            await update.effective_message.reply_text(
                f"❎ *{target.full_name}* (`{target.id}`) को एडमिन सूची से हटा दिया गया है।",
                parse_mode="Markdown",
            )
        else:
            await update.effective_message.reply_text("यह उपयोगकर्ता बॉट एडमिन सूची में नहीं है।")

    async def on_any_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)

    async def on_callback_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._record_update_user(update)
        q = update.callback_query
        if not q:
            return
        data = q.data or ""
        if data.startswith("m_info:"):
            token = data.split(":", 1)[1]
            info = self.member_info_tokens.get(token)
            if info:
                detail_text = (
                    f"Name: {info['name']}\n"
                    f"Username: {info['username']}\n"
                    f"ID: {info['id']}"
                )
                try:
                    await q.answer(text=detail_text, show_alert=True)
                except Exception:
                    pass
                try:
                    if q.message:
                        await q.message.reply_text(detail_text)
                except Exception:
                    pass
            else:
                try:
                    await q.answer(text="यह सूची पुरानी हो गई है, कृपया /members दोबारा चलाएँ।", show_alert=True)
                except Exception:
                    pass
            return

        if data.startswith("dm_next:"):
            token = data.split(":", 1)[1]
            _, note = await self.engine.handle_dm_next_click(context, token, q.message)
            try:
                await q.answer(text=note, show_alert=False)
            except Exception:
                pass
            return
        try:
            await q.answer()
        except Exception:
            pass

    async def on_poll_answer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        pa = update.poll_answer
        if pa and pa.user and not pa.user.is_bot:
            for c_id, s_obj in list(self.engine.active_sessions.items()):
                if c_id.startswith("group:"):
                    try:
                        g_cid = int(c_id.split(":", 1)[1])
                        self.storage.track_member(
                            chat_id=g_cid,
                            user_id=pa.user.id,
                            full_name=pa.user.full_name or f"User {pa.user.id}",
                            username=pa.user.username,
                        )
                    except Exception:
                        pass
        if not pa or not pa.user:
            return
        await self.engine.handle_poll_answer(
            context=context,
            poll_id=pa.poll_id,
            user=pa.user,
            option_ids=list(pa.option_ids or []),
        )

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            self.storage.cleanup_temp_files(max_age_seconds=60)
        except Exception:
            pass


def register_all_handlers(app: Application, handlers: QuizBotHandlers) -> None:
    cmd_map = {
        "start": handlers.cmd_start,
        "help": handlers.cmd_help,
        "boss": handlers.cmd_boss,
        "members": handlers.cmd_members,
        "id": handlers.cmd_id,
        "myscore": handlers.cmd_myscore,
        "wrongonly": handlers.cmd_wrongonly,
        "leaderboard": handlers.cmd_leaderboard,
        "quiz": handlers.cmd_quiz,
        "livequiz": handlers.cmd_livequiz,
        "test": handlers.cmd_test,
        "timequiz": handlers.cmd_timequiz,
        "timelivequiz": handlers.cmd_timelivequiz,
        "timetest": handlers.cmd_timetest,
        "result": handlers.cmd_result,
        "schedules": handlers.cmd_schedules,
        "canceltime": handlers.cmd_canceltime,
        "delay": handlers.cmd_delay,
        "quizdelay": handlers.cmd_quizdelay,
        "livequizdelay": handlers.cmd_livequizdelay,
        "testdelay": handlers.cmd_testdelay,
        "timer": handlers.cmd_timer,
        "shuffle": handlers.cmd_shuffle,
        "target": handlers.cmd_target,
        "neg": handlers.cmd_neg,
        "pause": handlers.cmd_pause,
        "resume": handlers.cmd_resume,
        "skip": handlers.cmd_skip,
        "stop": handlers.cmd_stop,
        "delquiz": handlers.cmd_delquiz,
        "status": handlers.cmd_status,
        "restart": handlers.cmd_restart,
        "setsavechannel": handlers.cmd_setsavechannel,
        "save": handlers.cmd_save,
        "qzplay": handlers.cmd_qzplay,
        "subfolder": handlers.cmd_subfolder,
        "folderdelete": handlers.cmd_folderdelete,
        "mute": handlers.cmd_mute,
        "unmute": handlers.cmd_unmute,
        "ban": handlers.cmd_ban,
        "kick": handlers.cmd_kick,
        "lockall": handlers.cmd_lockall,
        "unlockall": handlers.cmd_unlockall,
        "welcome": handlers.cmd_welcome,
        "chat": handlers.cmd_chat,
        "reply": handlers.cmd_reply,
        "admin": handlers.cmd_admin,
        "removeadmin": handlers.cmd_removeadmin,
    }
    for name, fn in cmd_map.items():
        app.add_handler(CommandHandler(name, fn))

    app.add_handler(CallbackQueryHandler(handlers.on_callback_query))
    app.add_handler(PollAnswerHandler(handlers.on_poll_answer))
    app.add_handler(ChatMemberHandler(handlers.greet_new_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handlers.on_any_message))
    app.add_error_handler(handlers.on_error)

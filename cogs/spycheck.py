"""Spycheck voice-channel party game cog, session state machine, and result card renderer."""

import asyncio
import colorsys
import io
import json
import os
import random
import re
import time
import traceback
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image, ImageDraw, ImageFont

DEBATE_TIME = 120
MIN_PLAYER_NUM = 4

EMOJI_STRIP_RE = re.compile(
    "["
    "\U00010000-\U0010ffff"
    "\u2600-\u27bf"
    "\u2300-\u23ff"
    "\u2b50"
    "]+",
    flags=re.UNICODE,
)


def strip_emojis(text: Optional[str]) -> str:
    """Remove Unicode emojis so Pillow renders text cleanly with NanumGothic."""
    if not text:
        return ""
    return EMOJI_STRIP_RE.sub("", text).strip()


async def create_result_image(
    answers_data: dict,
    assets_dir: str,
    round_num: Optional[int] = None,
    question: Optional[str] = None,
) -> io.BytesIO:
    """Render a 2-column PNG card summarizing the round's question and player answers."""
    width = 800
    num_players = len(answers_data)
    card_width = 355
    card_height = 80
    card_gap_x = 30
    card_gap_y = 12
    padding = 20

    font_path_bold = os.path.join(assets_dir, "fonts", "NanumGothic-Bold.ttf")
    font_path_reg = os.path.join(assets_dir, "fonts", "NanumGothic-Regular.ttf")

    try:
        title_font = ImageFont.truetype(font_path_bold, 22)
        font = ImageFont.truetype(font_path_bold, 18)
        small_font = ImageFont.truetype(font_path_reg, 15)
        question_font = ImageFont.truetype(font_path_reg, 16)
    except Exception as e:
        print(f"[Spycheck] Font load error: {e}, falling back to default", flush=True)
        title_font = ImageFont.load_default()
        font = ImageFont.load_default()
        small_font = ImageFont.load_default()
        question_font = ImageFont.load_default()

    measure_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    # Character-by-character wrapping handles Korean text without spaces
    def wrap_text_ko(text: str, font_obj, max_w: int) -> list[str]:
        lines = []
        current_line = ""
        for char in text:
            test_line = current_line + char
            bbox = measure_draw.textbbox((0, 0), test_line, font=font_obj)
            line_width = bbox[2] - bbox[0]
            if line_width > max_w:
                lines.append(current_line)
                current_line = char
            else:
                current_line = test_line
        if current_line:
            lines.append(current_line)
        return lines

    clean_question = strip_emojis(question) if question else "아래 답변을 보고 스파이를 추리하세요."
    q_text = f"질문: {clean_question}"
    wrapped_lines = wrap_text_ko(q_text, question_font, 710)

    question_line_height = 24
    num_q_lines = max(1, len(wrapped_lines))
    header_box_bottom = 58 + (num_q_lines * question_line_height) + 14
    header_height = header_box_bottom + 15

    num_rows = (num_players + 1) // 2
    height = header_height + (num_rows * (card_height + card_gap_y)) + padding

    image = Image.new("RGB", (width, height), color=(26, 28, 30))
    draw = ImageDraw.Draw(image)

    draw.rounded_rectangle(
        [(30, 15), (width - 30, header_height - 15)],
        radius=10,
        fill=(47, 49, 54),
        outline=(66, 70, 77),
        width=1,
    )

    title_text = f"SPYCHECK - ROUND {round_num}" if round_num else "SPYCHECK - RESULT"
    draw.text((45, 25), title_text, font=title_font, fill=(255, 255, 255))

    for idx, line in enumerate(wrapped_lines):
        draw.text((45, 58 + idx * question_line_height), line, font=question_font, fill=(185, 187, 190))

    # Circular alpha mask used to crop player avatars
    mask = Image.new("L", (50, 50), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.ellipse((0, 0, 50, 50), fill=255)

    async with aiohttp.ClientSession() as session:
        for i, (_, data) in enumerate(answers_data.items()):
            row = i // 2
            col = i % 2

            card_left = 30 + col * (card_width + card_gap_x)
            card_top = header_height + row * (card_height + card_gap_y)
            card_right = card_left + card_width
            card_bottom = card_top + card_height

            draw.rounded_rectangle(
                [(card_left, card_top), (card_right, card_bottom)],
                radius=10,
                fill=(47, 49, 54),
                outline=(66, 70, 77),
                width=1,
            )

            avatar_x = card_left + 15
            avatar_y = card_top + 15
            avatar_size = 50

            clean_name = strip_emojis(data["name"])
            clean_answer = strip_emojis(data["answer"])

            avatar_loaded = False
            if data["avatar"]:
                try:
                    async with session.get(data["avatar"], timeout=2) as resp:
                        if resp.status == 200:
                            avatar_bytes = await resp.read()
                            avatar_img = (
                                Image.open(io.BytesIO(avatar_bytes))
                                .resize((avatar_size, avatar_size))
                                .convert("RGBA")
                            )
                            circular_avatar = Image.new("RGBA", (avatar_size, avatar_size), (0, 0, 0, 0))
                            circular_avatar.paste(avatar_img, (0, 0), mask=mask)
                            image.paste(circular_avatar, (avatar_x, avatar_y), mask=circular_avatar)
                            avatar_loaded = True
                except Exception as e:
                    print(f"[Spycheck] Failed to load avatar for {clean_name}: {e}", flush=True)

            # Fall back to a deterministic HSV initial badge when avatar fetch fails
            if not avatar_loaded:
                color_hue = hash(clean_name) % 360
                r, g, b = colorsys.hsv_to_rgb(color_hue / 360.0, 0.6, 0.7)
                placeholder_color = (int(r * 255), int(g * 255), int(b * 255))

                draw.ellipse(
                    [(avatar_x, avatar_y), (avatar_x + avatar_size, avatar_y + avatar_size)],
                    fill=placeholder_color,
                    outline=(255, 255, 255),
                    width=1,
                )

                initial = clean_name[0] if clean_name else "?"
                initial_bbox = draw.textbbox((0, 0), initial, font=font)
                w_initial = initial_bbox[2] - initial_bbox[0]
                h_initial = initial_bbox[3] - initial_bbox[1]
                draw.text(
                    (avatar_x + (avatar_size - w_initial) / 2, avatar_y + (avatar_size - h_initial) / 2 - 2),
                    initial,
                    font=font,
                    fill=(255, 255, 255),
                )
            else:
                draw.ellipse(
                    [(avatar_x - 1, avatar_y - 1), (avatar_x + avatar_size + 1, avatar_y + avatar_size + 1)],
                    outline=(114, 137, 218),
                    width=2,
                )

            draw.text((avatar_x + avatar_size + 15, card_top + 16), clean_name, font=font, fill=(255, 255, 255))
            answer_label = "답변: "
            draw.text((avatar_x + avatar_size + 15, card_top + 44), answer_label, font=small_font, fill=(185, 187, 190))

            label_bbox = draw.textbbox((0, 0), answer_label, font=small_font)
            label_width = label_bbox[2] - label_bbox[0]

            draw.text(
                (avatar_x + avatar_size + 15 + label_width, card_top + 44),
                clean_answer,
                font=small_font,
                fill=(64, 196, 255),
            )

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


class AnswerView(discord.ui.View):
    """DM button view allowing a player to pick one answer per round."""

    def __init__(self, options, player, callback, timeout=15):
        super().__init__(timeout=timeout)
        self.options = options
        self.player = player
        self.callback = callback
        for idx, option in enumerate(options):
            button = discord.ui.Button(label=option, style=discord.ButtonStyle.primary, custom_id=str(idx))
            button.callback = self.button_callback
            self.add_item(button)

    async def button_callback(self, interaction: discord.Interaction):
        option_idx = int(interaction.data["custom_id"])
        chosen_option = self.options[option_idx]
        original_content = interaction.message.content

        lines = original_content.split("\n")
        filtered_lines = [line for line in lines if "⏱️ 답변 제한 시간:" not in line]
        clean_content = "\n".join(filtered_lines)
        new_content = f"{clean_content}\n\n✅ 선택한 답변: **{chosen_option}**"

        try:
            await interaction.response.edit_message(content=new_content, view=None)
        except Exception as e:
            print(f"[Spycheck] Error editing message in DM: {e}", flush=True)
        await self.callback(self.player, option_idx)
        self.stop()

    async def on_timeout(self):
        pass


class GameSession:
    """State machine driving a 3-round Spycheck match (DMs, mute control, voting, elimination)."""

    def __init__(self, guild_id, interaction, players, all_questions, assets_dir, recent_questions=None):
        self.guild_id = guild_id
        self.interaction = interaction
        self.players = players
        self.alive_players = list(players)
        self.spy = random.choice(players)
        self.recent_questions = recent_questions if recent_questions is not None else []
        self.all_questions = all_questions
        self.assets_dir = assets_dir
        self.task = None

    async def mute_all(self, members, mute_state: bool):
        """Server-mute or unmute members, ignoring missing permissions."""
        for m in members:
            try:
                await m.edit(mute=mute_state)
            except discord.Forbidden:
                pass
            except discord.HTTPException as e:
                print(f"[Spycheck] HTTP exception muting/unmuting {m.display_name}: {e}", flush=True)
            except Exception as e:
                print(f"[Spycheck] Unknown error muting/unmuting {m.display_name}: {e}", flush=True)

    async def cleanup(self):
        """Restore voice unmute state for all players when the game ends or cancels."""
        await self.mute_all(self.players, False)

    async def run(self):
        """Execute up to 3 rounds of questions, result cards, debate, and elimination votes."""
        try:
            for round_num in range(1, 4):
                await asyncio.sleep(2)
                await self.interaction.channel.send(f"━━━━━━━━━━━━━━━━━━━━━━\n🚩 **ROUND {round_num} 시작**")

                available_questions = [q for q in self.all_questions if q["question"] not in self.recent_questions]
                if len(available_questions) < 3:
                    self.recent_questions.clear()
                    available_questions = list(self.all_questions)

                chosen = random.choice(available_questions)
                self.recent_questions.append(chosen["question"])

                # Keep a rolling 70% question-history window to avoid repeats across consecutive rounds
                max_history = int(len(self.all_questions) * 0.7)
                if len(self.recent_questions) > max_history:
                    self.recent_questions.pop(0)

                choiced_cat = chosen["category"]
                question = chosen["question"]

                if choiced_cat == "PLAYER_SELECT":
                    options = [p.display_name for p in self.players]
                else:
                    options = chosen["options"]

                answers = {}
                answered_event = asyncio.Event()

                async def collect_answer(player, option_idx):
                    if player.id not in answers:
                        answers[player.id] = {
                            "name": player.display_name,
                            "answer": options[option_idx],
                            "avatar": player.display_avatar.url if player.display_avatar else None,
                        }
                    if len(answers) == len(self.alive_players):
                        answered_event.set()

                # Mute players and send prompts via DM; fall back to random answers if DMs are blocked
                await self.mute_all(self.players, True)

                end_time = int(time.time() + 25)
                dm_messages = {}
                dm_views = {}
                for p in self.alive_players:
                    view = AnswerView(options, p, collect_answer, timeout=25)
                    dm_views[p.id] = view
                    content = "당신은 **스파이**입니다. 질문에 답하고 의심을 피하세요!" if p == self.spy else f"**{question}**"
                    try:
                        msg = await p.send(f"[{round_num}라운드] {content}\n⏱️ 답변 제한 시간: <t:{end_time}:R>", view=view)
                        dm_messages[p.id] = msg
                    except discord.Forbidden:
                        print(f"[Spycheck] Could not send DM to {p.display_name}. Using random answer.", flush=True)
                        await collect_answer(p, random.randint(0, len(options) - 1))
                    except Exception as e:
                        print(f"[Spycheck] Error sending DM to {p.display_name}: {e}", flush=True)
                        await collect_answer(p, random.randint(0, len(options) - 1))

                timed_out_ids = set()
                try:
                    await asyncio.wait_for(answered_event.wait(), timeout=30)
                except asyncio.TimeoutError:
                    print("[Spycheck] Timeout waiting for answers. Filling missing ones randomly.", flush=True)
                    for p in self.alive_players:
                        if p.id not in answers:
                            timed_out_ids.add(p.id)
                            await collect_answer(p, random.randint(0, len(options) - 1))

                for p in self.alive_players:
                    if p.id in dm_views:
                        dm_views[p.id].stop()
                    if p.id in timed_out_ids and p.id in dm_messages:
                        msg = dm_messages[p.id]
                        lines = msg.content.split("\n")
                        filtered_lines = [line for line in lines if "⏱️ 답변 제한 시간:" not in line]
                        clean_content = "\n".join(filtered_lines)
                        new_content = f"{clean_content}\n\n⏰ 시간 초과로 랜덤 답변(**{answers[p.id]['answer']}**)이 자동 선택되었습니다."
                        try:
                            await msg.edit(content=new_content, view=None)
                        except Exception as e:
                            print(f"[Spycheck] Error updating DM timeout for {p.display_name}: {e}", flush=True)

                await self.mute_all(self.alive_players, False)

                combined_text = f"```md\n# ❓ {round_num}라운드 질문\n> {question} \n```\n"
                combined_text += "```ansi\n\u001b[1;34m[RESULT]\u001b[0m   \u001b[1;37m플레이어 답변\u001b[0m\n"
                for _, data in answers.items():
                    combined_text += f"•  \u001b[1;33m{data['name']}\u001b[0m: {data['answer']}\n"
                combined_text += "```"

                img_buffer = await create_result_image(
                    answers, assets_dir=self.assets_dir, round_num=round_num, question=question
                )
                await self.interaction.channel.send(
                    content=combined_text,
                    file=discord.File(fp=img_buffer, filename="result.png"),
                )

                vote_results = {}
                all_voted_event = asyncio.Event()

                async def process_vote(voter, voted_id):
                    vote_results[voter.id] = voted_id
                    if len(vote_results) == len(self.alive_players):
                        all_voted_event.set()

                class VoteView(discord.ui.View):
                    """Channel voting buttons for alive players to accuse a suspect or skip."""

                    def __init__(self, vote_players, vote_callback, timeout):
                        super().__init__(timeout=timeout)
                        self.alive_players = vote_players
                        for p_vote in vote_players:
                            btn = discord.ui.Button(
                                label=p_vote.display_name,
                                style=discord.ButtonStyle.danger,
                                custom_id=str(p_vote.id),
                            )
                            btn.callback = self.vote_button_callback
                            self.add_item(btn)
                        skip_btn = discord.ui.Button(label="기권", style=discord.ButtonStyle.secondary, custom_id="skip")
                        skip_btn.callback = self.vote_button_callback
                        self.add_item(skip_btn)
                        self.vote_callback = vote_callback

                    async def vote_button_callback(self, interaction_v: discord.Interaction):
                        voter_id = interaction_v.user.id
                        alive_ids = [p.id for p in self.alive_players]
                        if voter_id not in alive_ids:
                            await interaction_v.response.send_message(
                                "❌ 생존한 플레이어만 투표할 수 있습니다.", ephemeral=True
                            )
                            return

                        new_vote = interaction_v.data["custom_id"]
                        has_voted = voter_id in vote_results

                        if new_vote == "skip":
                            target_name = "기권"
                        else:
                            target_member = next((p for p in self.alive_players if str(p.id) == new_vote), None)
                            target_name = target_member.display_name if target_member else "알 수 없음"

                        if has_voted:
                            old_vote = vote_results[voter_id]
                            if old_vote == new_vote:
                                await interaction_v.response.send_message(
                                    f"이미 [{target_name}]에게 투표하셨습니다.", ephemeral=True
                                )
                                return

                            vote_results[voter_id] = new_vote
                            await interaction_v.response.send_message(
                                f"🔄 투표 대상이 [{target_name}](으)로 변경되었습니다.", ephemeral=True
                            )
                        else:
                            vote_results[voter_id] = new_vote
                            await interaction_v.response.send_message(f"✅ [{target_name}] 투표 완료", ephemeral=True)

                        await self.vote_callback(interaction_v.user, new_vote)

                v_view = VoteView(self.alive_players, process_vote, timeout=DEBATE_TIME)
                timer_msg = await self.interaction.channel.send(
                    "**토론 및 투표 시작!** (전원 투표 시 즉시 종료)", view=v_view
                )

                # Poll countdown every 2s normally, accelerating to 1s updates during the final 10s
                current_debate_time = DEBATE_TIME
                while current_debate_time > 0:
                    if all_voted_event.is_set():
                        break
                    sleep_step = 1 if current_debate_time <= 10 else 2
                    try:
                        await asyncio.wait_for(all_voted_event.wait(), timeout=sleep_step)
                        break
                    except asyncio.TimeoutError:
                        current_debate_time -= sleep_step
                        if current_debate_time <= 0:
                            break
                        prefix = "🚨 토론 종료 직전! 🚨 " if current_debate_time <= 10 else ""
                        try:
                            await timer_msg.edit(content=f"⏳ {prefix}남은 시간: {current_debate_time}초")
                        except discord.HTTPException:
                            pass

                v_view.stop()
                await self.interaction.channel.send("**투표가 마감되었습니다. 결과를 집계합니다.**")
                await asyncio.sleep(2)

                vote_counts = {}
                for v_id in vote_results.values():
                    vote_counts[v_id] = vote_counts.get(v_id, 0) + 1

                briefing = "🗳️ **최종 투표 집계 결과**\n```\n"
                for player in self.alive_players:
                    count = vote_counts.get(str(player.id), 0)
                    briefing += f"{player.display_name}: {count}표\n"
                briefing += f"기권: {vote_counts.get('skip', 0)}표\n```"
                await self.interaction.channel.send(briefing)

                counts = {}
                for v_id in vote_results.values():
                    if v_id == "skip":
                        continue
                    counts[v_id] = counts.get(v_id, 0) + 1

                if not counts:
                    await self.interaction.channel.send("🗳️ 아무도 탈락하지 않았습니다.")
                else:
                    max_votes = max(counts.values())
                    candidates = [k for k, v in counts.items() if v == max_votes]
                    if len(candidates) > 1:
                        await self.interaction.channel.send("🗳️ 동점표가 발생하여 탈락자가 없습니다.")
                    else:
                        eliminated_id = int(candidates[0])
                        eliminated_member = next(p for p in self.players if p.id == eliminated_id)
                        if eliminated_member == self.spy:
                            await self.mute_all(self.players, False)
                            await self.interaction.channel.send(
                                f"🎉 **{eliminated_member.display_name}님은 스파이였습니다! 시민 승리!**"
                            )
                            return
                        else:
                            await self.interaction.channel.send(
                                f"**{eliminated_member.display_name}**님은 선량한 시민이었습니다."
                            )
                            self.alive_players.remove(eliminated_member)
                            # Spy wins early if <= 2 survivors remain before the final round
                            if round_num < 3 and len(self.alive_players) <= 2:
                                await self.mute_all(self.players, False)
                                await self.interaction.channel.send(
                                    f"😈 **생존자가 {len(self.alive_players)}명 이하가 되어 스파이 {self.spy.display_name}의 조기 승리입니다!**"
                                )
                                return

                if round_num == 3:
                    await self.mute_all(self.players, False)
                    await self.interaction.channel.send(f"😈 **스파이 {self.spy.display_name}의 최종 승리입니다!**")
                    return

        except asyncio.CancelledError:
            print("[Spycheck] Game was cancelled.", flush=True)
        except Exception as e:
            print(f"[Spycheck] Error in game session: {e}", flush=True)
            traceback.print_exc()
        finally:
            await self.cleanup()


class DummyPlayer:
    """Mock player used by /시뮬레이션 to exercise the game loop without real DMs/voice."""

    def __init__(self, id, name):
        self.id = id
        self.display_name = name
        self.display_avatar = None

    async def edit(self, mute=False):
        print(f"[Sim] {self.display_name} mute={mute}", flush=True)

    async def send(self, content, view=None):
        print(f"[Sim DM -> {self.display_name}] {content}", flush=True)
        raise discord.Forbidden("Simulation blocked DM")


class SpycheckCog(commands.Cog):
    """Voice-channel Spycheck party game Cog."""

    def __init__(self, bot: commands.Bot, assets_dir: str):
        self.bot = bot
        self.assets_dir = assets_dir
        self.active_games: dict[int, GameSession] = {}
        self.guild_recent_questions: dict[int, list[str]] = {}
        self.all_questions = self._load_questions()

    def _load_questions(self) -> list[dict]:
        """Flatten categorized question entries from assets/questions.json."""
        questions_path = os.path.join(self.assets_dir, "questions.json")
        with open(questions_path, "r", encoding="utf-8") as f:
            json_data = json.load(f)
        questions: list[dict] = []
        for cat_name, cat_data in json_data["categories"].items():
            for q_text in cat_data["questions"]:
                questions.append(
                    {
                        "category": cat_name,
                        "question": q_text,
                        "options": cat_data["options"],
                    }
                )
        return questions

    @app_commands.command(name="마이크해제", description="현재 음성 채널에 있는 모든 인원의 음소거를 해제합니다.")
    @app_commands.guild_only()
    async def unmute_all(self, interaction: discord.Interaction):
        if interaction.user.voice is None:
            await interaction.response.send_message("음성 채널에 먼저 접속해 주세요!", ephemeral=True)
            return

        voice_channel = interaction.user.voice.channel
        members = voice_channel.members

        await interaction.response.defer(ephemeral=True)

        success_count = 0
        fail_count = 0

        for member in members:
            try:
                await member.edit(mute=False)
                success_count += 1
            except Exception as e:
                print(f"[Spycheck] Unmute error for {member.display_name}: {e}", flush=True)
                fail_count += 1

        await interaction.followup.send(
            f"✅ {success_count}명의 음소거를 해제했습니다. (실패: {fail_count}명)",
            ephemeral=True,
        )

    @app_commands.command(name="게임중단", description="현재 진행 중인 스파이체크 게임을 강제로 중단합니다.")
    @app_commands.guild_only()
    async def stop_game(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        if guild_id not in self.active_games:
            await interaction.response.send_message("현재 진행 중인 게임이 없습니다.", ephemeral=True)
            return

        game_session = self.active_games[guild_id]
        if game_session.task:
            game_session.task.cancel()

        del self.active_games[guild_id]
        await interaction.response.send_message("🛑 게임이 강제로 중단되었습니다. 모든 플레이어의 음소거가 해제됩니다.")

    @app_commands.command(name="게임시작", description="음성채널 인원과 스파이체크 게임을 시작합니다.")
    @app_commands.guild_only()
    async def start_game(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        if guild_id in self.active_games:
            await interaction.response.send_message("이미 이 서버에서 진행 중인 게임이 있습니다.", ephemeral=True)
            return

        if interaction.user.voice is None:
            await interaction.response.send_message("음성채널에 들어가 있지 않습니다.", ephemeral=True)
            return

        voice_channel = interaction.user.voice.channel
        players = [member for member in voice_channel.members if not member.bot]

        if len(players) < MIN_PLAYER_NUM:
            await interaction.response.send_message(f"최소 {MIN_PLAYER_NUM}명 이상이 필요합니다.", ephemeral=True)
            return

        await interaction.response.send_message(
            f"🎮 **게임을 준비합니다!** (참가자: {len(players)}명)\n각자의 DM을 확인해주세요!"
        )

        game_session = GameSession(
            guild_id,
            interaction,
            players,
            self.all_questions,
            assets_dir=self.assets_dir,
            recent_questions=self.guild_recent_questions.setdefault(guild_id, []),
        )

        async def run_session():
            try:
                await game_session.run()
            finally:
                if guild_id in self.active_games:
                    del self.active_games[guild_id]

        task = asyncio.create_task(run_session())
        game_session.task = task
        self.active_games[guild_id] = game_session

    @app_commands.command(name="시뮬레이션", description="개발용: 4명의 더미 봇으로 게임을 자동 시뮬레이션 합니다.")
    @app_commands.guild_only()
    async def simulate_game(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        if guild_id in self.active_games:
            await interaction.response.send_message("현재 실제 게임이 진행 중입니다.", ephemeral=True)
            return

        players = [
            DummyPlayer(101, "Alpha"),
            DummyPlayer(102, "Bravo"),
            DummyPlayer(103, "Charlie"),
            DummyPlayer(104, "Delta"),
        ]
        await interaction.response.send_message("🤖 **시뮬레이션 모드 가동!** (가상 참가자 4명)")

        game_session = GameSession(
            guild_id,
            interaction,
            players,
            self.all_questions,
            assets_dir=self.assets_dir,
            recent_questions=[],
        )

        async def run_sim():
            try:
                async def dummy_mute_all(members, state):
                    pass

                game_session.mute_all = dummy_mute_all
                await game_session.run()
            finally:
                if guild_id in self.active_games:
                    del self.active_games[guild_id]

        task = asyncio.create_task(run_sim())
        game_session.task = task
        self.active_games[guild_id] = game_session

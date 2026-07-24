import os
import re
import logging
import asyncio
import requests
import discord
from discord.ext import commands
from dotenv import load_dotenv
import prompts

load_dotenv()

# Setup Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("discord-ai-bot")

# Configurations
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
GITLAB_URL = os.getenv("GITLAB_URL", "https://gitlab.com").rstrip("/")
GITLAB_TOKEN = os.getenv("GITLAB_TOKEN")
COMPANY_LLM_URL = os.getenv("COMPANY_LLM_URL")
COMPANY_LLM_TOKEN = os.getenv("COMPANY_LLM_TOKEN")
MODEL_NAME = os.getenv("MODEL_NAME", "gpt-4o")

# Discord Intents
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

# ------------------------------------------------------------------
# LLM Core Functions
# ------------------------------------------------------------------
def query_llm(system_prompt: str, user_content: str) -> str:
    """ส่ง Prompt ทั่วไปไปที่ LLM API ของบริษัท"""
    return query_llm_messages(
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ]
    )

def query_llm_messages(messages: list) -> str:
    """ส่ง Message History แบบ Multi-turn ไปที่ LLM API"""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {COMPANY_LLM_TOKEN}"
    }
    payload = {
        "model": MODEL_NAME,
        "messages": messages,
        "temperature": 0.2
    }

    target_url = COMPANY_LLM_URL.rstrip("/")
    if not target_url.endswith("/chat/completions"):
        target_url = f"{target_url}/v1/chat/completions"

    try:
        res = requests.post(target_url, headers=headers, json=payload, timeout=180)
        res.raise_for_status()
        return res.json()["choices"][0]["message"]["content"]
    except Exception as e:
        logger.error(f"LLM Error: {str(e)} (Target URL: {target_url})")
        return f"⚠️ *(เกิดข้อผิดพลาดในการเรียกใช้ LLM: {str(e)})*"

# ------------------------------------------------------------------
# GitLab Helpers
# ------------------------------------------------------------------
def parse_gitlab_mr_url(url: str):
    """สกัด Project Path และ MR IID ออกจาก URL"""
    pattern = r"https?://[^/]+/(.+?)/-/merge_requests/(\d+)"
    match = re.search(pattern, url)
    if match:
        return match.group(1), match.group(2)
    return None, None

def fetch_mr_diffs(project_path: str, mr_iid: str):
    """ดึง Diff จาก GitLab API"""
    encoded_project_path = requests.utils.quote(project_path, safe='')
    headers = {"PRIVATE-TOKEN": GITLAB_TOKEN}
    
    diff_url = f"{GITLAB_URL}/api/v4/projects/{encoded_project_path}/merge_requests/{mr_iid}/diffs"
    res = requests.get(diff_url, headers=headers, timeout=30)
    
    if res.status_code != 200:
        logger.error(f"GitLab API Error {res.status_code}: {res.text}")
        return None

    diffs = res.json()
    code_changes = ""
    ignored_exts = ['.md', '.json', '.lock', '.png', '.jpg', '.yml', '.yaml', '.svg']

    for change in diffs:
        new_path = change.get('new_path', '')
        if change.get('deleted_file') or any(new_path.endswith(ext) for ext in ignored_exts):
            continue
        code_changes += f"File: {new_path}\n```{change['diff']}\n```\n\n"

    return code_changes.strip()

# ------------------------------------------------------------------
# AI Review & Follow-up Chat Logic
# ------------------------------------------------------------------
async def run_ai_review(project_path: str, mr_iid: str) -> str:
    """ประมวลผล Multi-Agent Review แบบ Parallel"""
    loop = asyncio.get_event_loop()
    
    code_changes = await loop.run_in_executor(None, fetch_mr_diffs, project_path, mr_iid)
    if not code_changes:
        return "❌ ไม่พบโค้ดที่สามารถรีวิวได้ หรือดึงข้อมูลจาก GitLab ไม่สำเร็จ (โปรดเช็คสิทธิ์ Token)"

    user_diff_input = f"จงรีวิว Git Diff ของไฟล์ต่อไปนี้:\n\n{code_changes}"

    # รันวิเคราะห์ขนานกัน 3 ด้าน
    sec_task = loop.run_in_executor(None, query_llm, prompts.SECURITY_PROMPT, user_diff_input)
    perf_task = loop.run_in_executor(None, query_llm, prompts.PERFORMANCE_PROMPT, user_diff_input)
    conv_task = loop.run_in_executor(None, query_llm, prompts.CONVENTION_PROMPT, user_diff_input)

    sec_report, perf_report, conv_report = await asyncio.gather(sec_task, perf_task, conv_task)

    # ให้ Lead Agent สรุปรายงาน
    combined_input = f"### Security:\n{sec_report}\n\n### Performance:\n{perf_report}\n\n### Conventions:\n{conv_report}"
    final_report = await loop.run_in_executor(None, query_llm, prompts.LEAD_PROMPT, combined_input)

    return final_report

async def send_response_in_chunks(message: discord.Message, text: str):
    """ส่งข้อความยาวตัดแบ่งชิ้นละไม่เกิน 1,900 ตัวอักษร"""
    if len(text) > 1900:
        chunks = [text[i:i+1900] for i in range(0, len(text), 1900)]
        for idx, chunk in enumerate(chunks):
            await message.reply(f"🤖 **[Part {idx+1}/{len(chunks)}]:**\n{chunk}")
    else:
        await message.reply(text)

async def handle_followup_chat(message: discord.Message):
    """ย้อนดูประวัติแชทจากการ Reply เพื่อสร้าง Context คุยโต้ตอบต่อ"""
    conversation_history = []
    curr = message
    
    # ย้อนดึงประวัติข้อความจาก Reply Chain สูงสุด 6 ข้อความย้อนหลัง
    depth = 0
    while curr and depth < 6:
        role = "assistant" if curr.author == bot.user else "user"
        # ตัดคำนำหน้า [AI Review Report] ออกถ้ามี เพื่อความสะอาดของ Context
        content = curr.content.replace("🤖 **[AI Review Report]:**", "").strip()
        conversation_history.insert(0, {"role": role, "content": content})
        
        if curr.reference and curr.reference.message_id:
            try:
                curr = await curr.channel.fetch_message(curr.reference.message_id)
            except Exception:
                break
        else:
            break
        depth += 1

    system_prompt = (
        "คุณคือ Senior Software Engineer และ Code Reviewer ผู้ช่วยของทีม "
        "หน้าที่ของคุณคือตอบคำถาม อธิบายเพิ่มเติม อัปเดตการวิเคราะห์ หรือช่วยแก้ไขโค้ด "
        "ตามข้อซักถามของผู้ใช้โดยอ้างอิงจากประวัติการรีวิวโค้ดก่อนหน้านี้"
    )

    messages = [{"role": "system", "content": system_prompt}] + conversation_history

    loop = asyncio.get_event_loop()
    status_msg = await message.reply("💭 **กำลังคิดและวิเคราะห์คำถามเพิ่มเติมให้ครับ...**")
    
    response = await loop.run_in_executor(None, query_llm_messages, messages)
    await status_msg.delete()
    
    await send_response_in_chunks(message, response)

# ------------------------------------------------------------------
# Discord Events
# ------------------------------------------------------------------
@bot.event
async def on_ready():
    logger.info(f"🤖 Discord AI Review Bot Ready! Logged in as {bot.user}")

@bot.event
async def on_message(message: discord.Message):
    if message.author == bot.user:
        return

    # Case 1: ตรวจจับลิงก์ Merge Request (เริ่มการ Review ใหม่)
    if "/-/merge_requests/" in message.content:
        project_path, mr_iid = parse_gitlab_mr_url(message.content)
        
        if project_path and mr_iid:
            status_msg = await message.reply(
                f"🔎 **ตรวจพบลิงก์ MR!** กำลังดึงโค้ดจาก `{project_path}` (MR !{mr_iid}) ให้ AI รีวิวสักครู่นะครับ..."
            )
            
            review_report = await run_ai_review(project_path, mr_iid)
            await status_msg.delete()
            
            await send_response_in_chunks(message, f"🤖 **[AI Review Report]:**\n{review_report}")
            return

    # Case 2: การแชทคุยต่อโดยการกด Reply หาข้อความของบอท
    if message.reference and message.reference.message_id:
        try:
            replied_msg = await message.channel.fetch_message(message.reference.message_id)
            # ถ้าข้อความที่ Reply ไปหาเป็นข้อความของบอท
            if replied_msg.author == bot.user:
                await handle_followup_chat(message)
                return
        except Exception as e:
            logger.error(f"Error fetching referenced message: {str(e)}")

    await bot.process_commands(message)

if __name__ == "__main__":
    bot.run(DISCORD_BOT_TOKEN)
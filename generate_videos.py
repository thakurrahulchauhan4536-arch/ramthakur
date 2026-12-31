import os
import sys
import time
import json
import shutil
import math
import requests
import cloudinary
import cloudinary.uploader
from PIL import Image
from gradio_client import Client, handle_file
from gradio_client.exceptions import AppError

# ---------- ENV ----------
TOKEN = None  # Fresh IP quota (anonymous)

CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "")
PROMPTS_URL = os.environ.get("PROMPTS_URL", "").strip()
RUN_ID = os.environ.get("RUN_ID", "run_unknown")
RETRY_ROUND = os.environ.get("RETRY_ROUND", "0").strip()

cloudinary.config(
    cloud_name=CLOUDINARY_CLOUD_NAME,
    api_key=CLOUDINARY_API_KEY,
    api_secret=CLOUDINARY_API_SECRET,
    secure=True,
)

# ---------- CONFIG ----------
WORKER_URL = "Lightricks/LTX-2.5"
SAVE_DIR = "generated_videos"
RAW_IMG_DIR = "input_images"
PROC_IMG_DIR = "processed_images"
FAILED_FILE = "failed_prompts.json"

VIDEOS_PER_JOB = 1
DURATION = 5.0
MAX_RETRIES = 5
WAIT_SECONDS = 10

# 🔥 LTX-2.5 min dimension = 512 (width/height must be >= 512 and div by 32)
ASPECT_CONFIG = {
    "short": {"w": 512, "h": 768, "label": "9:16 Vertical (Shorts/Reels)"},
    "long":  {"w": 1024, "h": 576, "label": "16:9 Horizontal (YouTube Long)"},  # fixed >=512
}

for d in [SAVE_DIR, RAW_IMG_DIR, PROC_IMG_DIR]:
    os.makedirs(d, exist_ok=True)


def load_prompts():
    if PROMPTS_URL:
        print(f"⬇️ Prompts download: {PROMPTS_URL}")
        r = requests.get(PROMPTS_URL, timeout=60)
        r.raise_for_status()
        data = r.json()
        print(f"✅ {len(data)} prompts mile")
        return data

    if os.path.exists("prompts.txt"):
        with open("prompts.txt", "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
        return [{"block_id": f"b{i+1:02d}", "ltx_prompt": p, "video_type": "short"} for i, p in enumerate(lines)]

    print("❌ prompts.txt / PROMPTS_URL dono nahi mile!")
    return []


PROMPTS = load_prompts()

GLOBAL_VIDEO_TYPE = "short"
if PROMPTS and isinstance(PROMPTS[0], dict):
    GLOBAL_VIDEO_TYPE = PROMPTS[0].get("video_type", "short")

print(f"🎞️ Detected video_type: {GLOBAL_VIDEO_TYPE} → {ASPECT_CONFIG.get(GLOBAL_VIDEO_TYPE, ASPECT_CONFIG['short'])}")


def make_client():
    for attempt in range(1, 4):
        try:
            return Client(WORKER_URL, token=TOKEN) if TOKEN else Client(WORKER_URL)
        except Exception as e:
            print(f"❌ Client error try {attempt}/3: {str(e)[:120]}")
            time.sleep(10)
    raise RuntimeError("Client banane me fail ho gaya")


def prepare_image_for_ltx(block_id, image_url, video_type):
    cfg = ASPECT_CONFIG.get(video_type, ASPECT_CONFIG["short"])
    target_w, target_h = cfg["w"], cfg["h"]

    if not image_url or not str(image_url).startswith("http"):
        print(f"   ⚠️ [{block_id}] image URL nahi mila")
        return None, target_w, target_h

    raw_path = os.path.join(RAW_IMG_DIR, f"raw_{block_id}.jpg")
    proc_path = os.path.join(PROC_IMG_DIR, f"proc_{block_id}.jpg")

    try:
        print(f"   🖼️ [{block_id}] Downloading Bing image...")
        r = requests.get(image_url, stream=True, timeout=60)
        r.raise_for_status()
        with open(raw_path, "wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)
        print(f"   ✅ Raw saved ({os.path.getsize(raw_path)/1024:.1f} KB)")
    except Exception as e:
        print(f"   ❌ [{block_id}] download fail: {str(e)[:150]}")
        return None, target_w, target_h

    try:
        img = Image.open(raw_path).convert("RGB")
        w, h = img.size
        print(f"   📐 Raw size: {w}x{h} | Target: {target_w}x{target_h} ({cfg['label']})")

        # Trim "Made with AI" badge from top-right
        trim_top = int(h * 0.03)
        trim_right = int(w * 0.10)
        if (w - trim_right) > 0 and (h - trim_top) > 0:
            img = img.crop((0, trim_top, w - trim_right, h))
            w, h = img.size
            print(f"   ✂️ Watermark trim ke baad: {w}x{h}")

        # Center crop to target aspect ratio
        target_ratio = target_w / target_h
        current_ratio = w / h

        if current_ratio > target_ratio:
            new_w = int(h * target_ratio)
            start_x = (w - new_w) // 2
            img = img.crop((start_x, 0, start_x + new_w, h))
        else:
            new_h = int(w / target_ratio)
            start_y = (h - new_h) // 2
            img = img.crop((0, start_y, w, start_y + new_h))

        img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
        img.save(proc_path, format="JPEG", quality=95)

        print(f"   ✅ Auto-cropped: {proc_path} ({target_w}x{target_h}, {os.path.getsize(proc_path)/1024:.1f} KB)")
        return proc_path, target_w, target_h

    except Exception as e:
        print(f"   ❌ [{block_id}] process fail: {str(e)[:150]}")
        return None, target_w, target_h


def upload_to_cloudinary(local_path, block_id):
    public_id = f"clips/{RUN_ID}/video_{block_id}"
    result = cloudinary.uploader.upload(
        local_path,
        resource_type="video",
        public_id=public_id,
        overwrite=True,
    )
    return result["secure_url"]


def upload_failed_to_cloudinary(failed_list, machine_id):
    if not failed_list:
        return
    public_id = f"ltx_failed/{RUN_ID}_machine_{machine_id}_round_{RETRY_ROUND}"
    try:
        cloudinary.uploader.upload(
            json.dumps(failed_list, ensure_ascii=False).encode("utf-8"),
            resource_type="raw",
            public_id=public_id,
            overwrite=True,
        )
        print(f"☁️ Failed prompts uploaded to Cloudinary: {public_id}")
    except Exception as ce:
        print(f"⚠️ Cloudinary failed-prompts upload error: {str(ce)[:150]}")


def main():
    machine_id = int(sys.argv[1]) if len(sys.argv) > 1 else 1

    if not PROMPTS:
        print("❌ prompts khali hai!")
        sys.exit(0)

    total_jobs = math.ceil(len(PROMPTS) / VIDEOS_PER_JOB)

    if machine_id < 1 or machine_id > total_jobs:
        print(f"❌ Job {machine_id} out of range (1-{total_jobs})")
        sys.exit(0)

    start_idx = (machine_id - 1) * VIDEOS_PER_JOB
    end_idx = min(start_idx + VIDEOS_PER_JOB, len(PROMPTS))
    my_prompts = PROMPTS[start_idx:end_idx]

    print(f"🔁 Job {machine_id}/{total_jobs} | Prompts: {len(my_prompts)} | RUN_ID: {RUN_ID} | ROUND: {RETRY_ROUND}")

    try:
        ip = requests.get("https://api.ipify.org", timeout=10).text.strip()
        print(f"🌐 Job IP: {ip}")
    except Exception:
        pass

    client = make_client()
    video_count = 0
    failed_list = []

    for i, item in enumerate(my_prompts, 1):
        block_id = item.get("block_id", f"b{start_idx + i:02d}")
        prompt = item.get("ltx_prompt", "")
        image_url = item.get("avatar_image_url") or item.get("image_url")
        video_type = item.get("video_type", GLOBAL_VIDEO_TYPE)

        if not prompt:
            print(f"⚠️ {block_id}: prompt khali — skip")
            failed_list.append(item)
            continue

        print(f"\n🎬 Prompt {i}/{len(my_prompts)} — block: {block_id} | type: {video_type}")

        proc_img_path, target_w, target_h = prepare_image_for_ltx(block_id, image_url, video_type)

        if not proc_img_path:
            print(f"   ⚠️ Image prepare fail — skip")
            failed_list.append(item)
            continue

        success = False

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                print(f"⏳ Try {attempt}/{MAX_RETRIES} — {DURATION}s at {target_w}x{target_h}...")

                result = client.predict(
                    prompt=prompt,
                    image_path=handle_file(proc_img_path),
                    height=target_h,
                    width=target_w,
                    duration_s=DURATION,
                    seed=42,
                    decoder="conv",
                    auto_len=False,
                    randomize_seed=False,
                    do_enhance=False,
                    api_name="/run",
                )

                video_data = result[0] if isinstance(result, (list, tuple)) else result
                video_path = video_data["video"] if isinstance(video_data, dict) else video_data

                if not video_path or not os.path.exists(str(video_path)):
                    raise RuntimeError(f"Video path missing: {video_path}")

                filename = os.path.join(SAVE_DIR, f"video_{block_id}.mp4")
                shutil.copy(video_path, filename)
                video_count += 1
                print(f"🎉 Save: {filename}")

                try:
                    url = upload_to_cloudinary(filename, block_id)
                    print(f"☁️ Cloudinary: {url}")
                except Exception as ce:
                    raise RuntimeError(f"Cloudinary upload fail ({block_id}): {str(ce)[:150]}")

                success = True
                break

            except AppError as e:
                err = str(e).lower()
                print(f"⚠️ AppError (Try {attempt}/{MAX_RETRIES}): {str(e)[:150]}")
                if "runs limit" in err or "quota" in err or "zerogpu" in err or "capacity" in err:
                    print("⏸️ Runs/Quota limit on this IP — next attempt...")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)

            except Exception as e:
                print(f"❌ Error (Try {attempt}/{MAX_RETRIES}): {str(e)[:150]}")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)

        if not success:
            print(f"⏭️ {block_id} {MAX_RETRIES} baar fail — skip, failed list me")
            failed_list.append(item)

        time.sleep(2)

    if failed_list:
        with open(FAILED_FILE, "w", encoding="utf-8") as f:
            json.dump(failed_list, f, ensure_ascii=False, indent=2)
        print(f"\n📝 {len(failed_list)} failed prompts saved in {FAILED_FILE}")
        upload_failed_to_cloudinary(failed_list, machine_id)

    print(f"\n✅ Job {machine_id} complete: {video_count}/{len(my_prompts)} videos")


if __name__ == "__main__":
    main()

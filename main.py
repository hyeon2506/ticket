from __future__ import annotations

import argparse
import base64
from collections import deque
from datetime import datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
import time

import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright


def now_ms() -> float:
    return time.perf_counter() * 1000.0


def load_config(config_path: Path) -> dict:
    if not config_path.exists():
        raise FileNotFoundError(
            f"설정 파일이 없어요: {config_path} (config.example.json을 복사해 config.json을 만들어 주세요)"
        )
    with config_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def resolve_target_datetime(
    month: int, day: int, hour: int, minute: int, second: int = 0
) -> datetime:
    now = datetime.now()
    year = now.year
    while True:
        try:
            candidate = datetime(year, month, day, hour, minute, second)
            if candidate > now:
                return candidate
        except ValueError:
            pass
        year += 1


def wait_until(target_dt: datetime) -> None:
    while True:
        rem = (target_dt - datetime.now()).total_seconds()
        if rem <= 0:
            break
        if rem > 1.0:
            time.sleep(min(0.2, rem - 0.5))
        else:
            time.sleep(0.005)


def capture_region_cdp(cdp, region: list[int], scale: float = 0.5) -> Image.Image:
    left, top, right, bottom = region
    res = cdp.send(
        "Page.captureScreenshot",
        {
            "format": "jpeg",
            "quality": 75,
            "fromSurface": True,
            "clip": {
                "x": left,
                "y": top,
                "width": right - left,
                "height": bottom - top,
                "scale": scale,
            },
        },
    )
    raw = base64.b64decode(res["data"])
    return Image.open(BytesIO(raw)).convert("RGB")


def find_top_right_fast(
    img: Image.Image,
    target: list[int],
    tol: int = 25,
    scale: float = 0.5,
    row_height: int = 30,
    min_points: int = 10,
) -> tuple[float, float] | None:
    arr = np.asarray(img, dtype=np.int16)
    t = np.array(target, dtype=np.int16)
    mask = np.all(np.abs(arr - t) <= tol, axis=2)

    ys, xs = np.nonzero(mask)
    if len(xs) < min_points:
        return None

    # 위쪽 줄 우선, 같은 줄이면 오른쪽 우선
    scaled_row_h = max(1.0, row_height * scale)
    keys = (ys // scaled_row_h) * 1_000_000 - xs
    best_idx = int(np.argmin(keys))

    bx, by = xs[best_idx], ys[best_idx]
    near = (np.abs(xs - bx) <= 12) & (np.abs(ys - by) <= 12)
    return float(xs[near].mean()) / scale, float(ys[near].mean()) / scale


def find_clusters_fallback(
    img: Image.Image,
    target: list[int],
    tol: int = 25,
    step: int = 4,
    min_points: int = 10,
    row_height: int = 30,
) -> list[tuple[int, int]]:
    rgb = img.convert("RGB")
    w, h = rgb.size
    pixels = rgb.load()

    matched = set()
    for y in range(0, h, step):
        for x in range(0, w, step):
            r, g, b = pixels[x, y]
            if (
                abs(r - target[0]) <= tol
                and abs(g - target[1]) <= tol
                and abs(b - target[2]) <= tol
            ):
                matched.add((x, y))

    visited = set()
    centers: list[tuple[int, int]] = []
    for pt in matched:
        if pt in visited:
            continue
        queue = deque([pt])
        visited.add(pt)
        cluster = []
        while queue:
            cx, cy = queue.popleft()
            cluster.append((cx, cy))
            for dx in (-step, 0, step):
                for dy in (-step, 0, step):
                    nxt = (cx + dx, cy + dy)
                    if nxt in matched and nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)
        if len(cluster) >= min_points:
            centers.append(
                (
                    sum(p[0] for p in cluster) // len(cluster),
                    sum(p[1] for p in cluster) // len(cluster),
                )
            )

    centers.sort(key=lambda p: (p[1] // max(1, row_height), -p[0]))
    return centers


def cdp_click(cdp, x: float, y: float) -> None:
    cdp.send(
        "Input.dispatchMouseEvent",
        {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
    )
    cdp.send(
        "Input.dispatchMouseEvent",
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
    )


def wait_color_and_click(
    page,
    cdp,
    rgb: list[int],
    region: list[int],
    tol: int,
    scale: float,
    row_height: int,
    timeout_sec: float = 8.0,
    label: str = "색버튼",
) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        t0 = now_ms()
        shot = capture_region_cdp(cdp, region, scale=scale)
        pos = find_top_right_fast(shot, rgb, tol=tol, scale=scale, row_height=row_height)
        if pos:
            x = region[0] + pos[0]
            y = region[1] + pos[1]
            cdp_click(cdp, x, y)
            print(f"[{label}] 클릭 ({x:.0f}, {y:.0f}) | {now_ms() - t0:.1f}ms")
            return True
        page.wait_for_timeout(40)
    print(f"[{label}] 제한 시간 내 미발견")
    return False


def click_text_if_present(page, text: str, timeout_ms: int = 2500) -> bool:
    if not text:
        return True
    loc = page.get_by_text(text, exact=False).locator("visible=true").first
    try:
        loc.wait_for(state="visible", timeout=timeout_ms)
        loc.click()
        print(f"[날짜/시간] '{text}' 클릭")
        return True
    except Exception:
        print(f"[날짜/시간] '{text}' 미발견")
        return False


def step5_final_loop(page, cdp, cfg: dict) -> None:
    colors = cfg["colors"]
    regions = cfg["regions"]
    target_rgb = colors["target_rgb"]
    tol = colors.get("tolerance", 25)
    scale = colors.get("scale", 0.5)
    row_height = colors.get("row_height", 30)

    target_region = regions["target"]
    next_x, next_y = regions["next_pos"]
    max_loops = cfg.get("max_final_loops", 20)
    loop_wait_ms = cfg.get("loop_wait_ms", 200)

    for idx in range(1, max_loops + 1):
        t_start = now_ms()
        t0 = now_ms()
        shot = capture_region_cdp(cdp, target_region, scale=scale)
        pos = find_top_right_fast(
            shot, target_rgb, tol=tol, scale=scale, row_height=row_height
        )
        find_ms = now_ms() - t0

        if pos:
            x = target_region[0] + pos[0]
            y = target_region[1] + pos[1]

            t1 = now_ms()
            cdp_click(cdp, x, y)
            c1_ms = now_ms() - t1

            t2 = now_ms()
            cdp_click(cdp, next_x, next_y)
            c2_ms = now_ms() - t2

            print(
                f"[5단계-{idx}] ({x:.0f},{y:.0f})->다음 | "
                f"탐색 {find_ms:.1f}ms, 1차 {c1_ms:.1f}ms, 2차 {c2_ms:.1f}ms, "
                f"합계 {now_ms() - t_start:.1f}ms"
            )
        else:
            # 폴백: 목표 색 영역을 못 찾았을 때 같은 색 영역을 다시 찾아 클릭
            shot_full = capture_region_cdp(cdp, target_region, scale=1.0)
            clusters = find_clusters_fallback(
                shot_full, target_rgb, tol=tol, row_height=row_height
            )
            if not clusters:
                print(f"[5단계-{idx}] 폴백 실패: 목표 색 미발견")
                break
            fx = target_region[0] + clusters[0][0]
            fy = target_region[1] + clusters[0][1]
            cdp_click(cdp, fx, fy)
            print(f"[5단계-{idx}] 폴백 클릭 ({fx}, {fy}) | {now_ms() - t_start:.1f}ms")

        page.wait_for_timeout(loop_wait_ms)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json", help="설정 JSON 파일 경로")
    args = parser.parse_args()

    cfg = load_config(Path(args.config))
    sched = cfg["schedule"]
    pick = cfg["pick"]
    colors = cfg["colors"]
    regions = cfg["regions"]

    target_dt = resolve_target_datetime(
        sched["month"],
        sched["day"],
        sched["hour"],
        sched["minute"],
        sched.get("second", 0),
    )
    preopen_dt = target_dt - timedelta(seconds=sched.get("preopen_seconds", 15))
    refresh_dt = target_dt - timedelta(seconds=sched.get("refresh_before_seconds", 1.0))

    if datetime.now() < preopen_dt:
        print(f"브라우저 사전 준비 대기 중 -> {preopen_dt:%Y-%m-%d %H:%M:%S}")
        wait_until(preopen_dt)

    viewport = cfg.get("viewport", {"width": 1280, "height": 800})

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_page(viewport=viewport)
        cdp = page.context.new_cdp_session(page)

        page.goto(cfg["url"], wait_until="domcontentloaded")
        print(f"새로고침 대기 중 -> {refresh_dt:%Y-%m-%d %H:%M:%S}")

        # 1~2단계: 대기 후 1초 전 새로고침 -> 정각 진입
        if datetime.now() < refresh_dt:
            wait_until(refresh_dt)
        t_reload = now_ms()
        cdp.send("Page.reload", {"ignoreCache": False})
        print(f"새로고침 요청 ({now_ms() - t_reload:.1f}ms) -> 정각 대기")
        wait_until(target_dt)

        # 3단계: 새로고침 후 변경된 버튼 색 영역 클릭
        wait_color_and_click(
            page,
            cdp,
            rgb=colors["enter_rgb"],
            region=regions["enter"],
            tol=colors.get("tolerance", 25),
            scale=colors.get("scale", 0.5),
            row_height=colors.get("row_height", 30),
            timeout_sec=cfg.get("enter_timeout_sec", 10.0),
            label="진입색",
        )

        # 4단계: 월·일·시간 선택
        click_text_if_present(page, pick.get("month", ""))
        click_text_if_present(page, pick.get("day", ""))
        click_text_if_present(page, pick.get("time", ""))

        # 5단계: 최종 색 클릭 -> 다음 좌표 (실패 시 설정 색 재탐색 클릭)
        step5_final_loop(page, cdp, cfg)

        browser.close()


if __name__ == "__main__":
    main()

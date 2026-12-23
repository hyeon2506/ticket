import argparse
import base64
from io import BytesIO
import json
from pathlib import Path
from PIL import Image
from playwright.sync_api import sync_playwright

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://example.com")
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    viewport = cfg.get("viewport", {"width": 1280, "height": 800})

    clicks = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_page(viewport=viewport)
        cdp = page.context.new_cdp_session(page)

        def on_pick(source, payload):
            x = int(round(payload["x"]))
            y = int(round(payload["y"]))
            mode = payload["mode"]

            # 클릭 지점의 실제 렌더링 픽셀 RGB 읽기
            res = cdp.send(
                "Page.captureScreenshot",
                {
                    "format": "png",
                    "fromSurface": True,
                    "clip": {"x": max(0, x - 1), "y": max(0, y - 1), "width": 3, "height": 3, "scale": 1},
                },
            )
            img = Image.open(BytesIO(base64.b64decode(res["data"]))).convert("RGB")
            px = img.getpixel((img.width // 2, img.height // 2))
            rgb = [px[0], px[1], px[2]]

            clicks.append((x, y, rgb))
            print(f"[{len(clicks)}] mode={mode} | pos=({x}, {y}) | rgb={rgb}")

            if mode == "region" and len(clicks) >= 2:
                x1, y1, _ = clicks[-2]
                x2, y2, _ = clicks[-1]
                box = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
                print(f"  -> 구역 JSON: {json.dumps(box)}")
            elif mode == "rgb":
                print(f"  -> RGB JSON: {json.dumps(rgb)}")
            elif mode == "next":
                print(f"  -> next_pos JSON: {json.dumps([x, y])}")

        page.expose_binding("pyPick", on_pick)

        # Shift+클릭: RGB만 / Alt+클릭: 다음 버튼 좌표 / 일반 클릭: 구역 2점(좌상단 -> 우하단)
        page.add_init_script(
            """
            window.addEventListener("click", (e) => {
                let mode = "region";
                if (e.shiftKey) mode = "rgb";
                else if (e.altKey) mode = "next";
                window.pyPick({ x: e.clientX, y: e.clientY, mode });
            }, true);
            """
        )

        page.goto(args.url, wait_until="domcontentloaded")
        print("안내: 일반 클릭 2번 = 구역 [x1,y1,x2,y2] | Shift+클릭 = RGB | Alt+클릭 = next_pos")
        print("끝내려면 브라우저 창을 닫거나 터미널에서 Ctrl+C를 누르세요.")

        try:
            page.wait_for_timeout(10_000_000)
        except Exception:
            pass
        finally:
            browser.close()

if __name__ == "__main__":
    main()

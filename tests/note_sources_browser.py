"""Open real notes written by SourceCaptureUITests in the web UI."""

import argparse
import os
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:19861")
    parser.add_argument("--chrome", default=os.environ.get("CHROMIUM", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
    parser.add_argument("--frame-only", nargs="?", const="iPad recognized excerpt",
                        help="Check a bilingual OCR receipt, optionally using the first line as an identifier")
    args = parser.parse_args()
    cases = {"iPad chapter excerpt": ("航海样本", "第 2 章"),
             "iPad PDF excerpt": ("观测图册", "第 2 页"),
             "iPad film excerpt": ("潮汐样片", "第 2 段")}
    if args.frame_only:
        cases = {args.frame_only: ("潮汐样片", "第 2 段")}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chrome, headless=True, args=["--disable-gpu"])
        try:
            context = browser.new_context(viewport={"width": 1040, "height": 780}, service_workers="block")
            origin = urlsplit(args.url).netloc
            context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).netloc == origin else route.abort())
            page = context.new_page()
            page.set_default_timeout(15000)
            response = page.request.get(args.url + "/api/notes")
            assert response.ok
            notes = {row["text"].split("\n", 1)[0]: row for row in reversed(response.json()["notes"]) if row["text"]}
            assert set(cases) <= notes.keys(), f"Missing actual simulator notes: {set(cases) - notes.keys()}"
            page.goto(args.url, wait_until="domcontentloaded")
            page.wait_for_function("typeof setChip === 'function' && storageOwner === 'user:capture'")
            page.evaluate("setChip('notes')")
            for text, (title, position) in cases.items():
                row = notes[text]
                if args.frame_only:
                    assert not row["media"]
                    assert "harbor survey" in row["text"].lower() and "潮汐观察记录" in row["text"]
                source = row["source"]
                card = page.locator(f"#note{row['id']}")
                expect(card).to_contain_text(text)
                if args.frame_only:
                    expect(card).to_contain_text("潮汐观察记录")
                button = card.get_by_role("button", name=f"回到出处 · {title} · {position}", exact=False)
                expect(button).to_be_visible()
                button.click()
                if source["kind"] == "book":
                    expect(page.locator("#rdTitle")).to_have_text(title)
                    expect(page.locator("#rdLoad")).to_be_hidden(timeout=15000)
                    if "chapter" in source:
                        expect(page.locator("#rdFlow")).to_contain_text("抵达灯塔")
                        assert page.evaluate("rd.ch") == source["chapter"] == 1
                    else:
                        page.wait_for_function("rd.page === 1 && !!rd.pdf")
                        assert source["page"] == 1
                    page.go_back(wait_until="commit")
                    expect(page.locator("#reader")).to_be_hidden()
                else:
                    expect(page.locator("#watch")).to_be_visible()
                    now = page.wait_for_function(
                        """anchor => {
                          const video = document.querySelector('#watchBody video');
                          if (!video || !watching || watching.part !== anchor.part || video.seeking ||
                              !(video.currentTime >= anchor.seconds - .15 && video.currentTime <= anchor.seconds + 1)) return false;
                          video.pause();
                          return video.currentTime;
                        }""", arg=source).json_value()
                    assert source["part"] == 1 and source["seconds"] >= 5
                    assert abs(now - source["seconds"]) <= 1
                print(f"PASS {text}: web returned to {title}, {position}", flush=True)
        finally:
            browser.close()


if __name__ == "__main__":
    main()

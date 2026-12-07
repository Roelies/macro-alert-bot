name: 24/7 Macro & Crypto Alert Monitor

on:
  schedule:
    - cron: '*/5 * * * *'
  workflow_dispatch:

permissions:
  contents: write

jobs:
  check-feeds:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'

      - name: Install dependencies
        run: pip install feedparser requests google-genai

      - name: Run Primary-Source Monitor
        env:
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
        run: python macro_alert_github.py

      - name: Save seen announcements state
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "github-actions[bot]@https://github.com"
          git add seen_announcements.json
          git diff --staged --quiet || git commit -m "Update seen announcements"
          git push

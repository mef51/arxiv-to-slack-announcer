#!/usr/bin/env python3
"""Post new arXiv papers that match a keyword list to a Slack channel.

Reads an arXiv RSS feed (https://rss.arxiv.org/rss/<categories>), filters the
day's announcements on keywords in the title and abstract, and posts each
match to Slack, with the abstract as a threaded reply.

Settings:
    config.yaml        categories, keywords, quotes (see comments in the file)
    SLACK_BOT_TOKEN_arxiv    Slack bot token (xoxb-...)
    SLACK_CHANNEL_ID   channel to post to (or pass --channel)
    SLACK_TEST_CHANNEL_ID  optional test channel, used with --test-channel

The two SLACK_ values can be environment variables or lines in a .env file
next to this script.
"""

import argparse
import html
import logging
import os
import random
import re
import sys
import time

import feedparser
import requests
import yaml

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
RSS_BASE = "https://rss.arxiv.org/rss/"
SLACK_TEXT_LIMIT = 3000  # max characters in one Slack text block

DEFAULT_CONFIG = {
    "categories": ["astro-ph"],
    "keywords": [],
    "case_sensitive_keywords": [],
    "announce_types": ["new", "cross"],
    "post_abstract": True,
    "max_authors": 3,
    "post_when_empty": True,
    "empty_message": "No new arXiv papers matched the keywords today.",
    "quotes": [],
    "extra_quotes_file": None,
}


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def load_dotenv(path):
    """Read KEY=value lines from a .env file into os.environ.

    Values already set in the environment (e.g. from .bashrc) take priority.
    """
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def load_config(path):
    with open(path, encoding="utf-8") as f:
        config = {**DEFAULT_CONFIG, **(yaml.safe_load(f) or {})}

    # Optional private file with in-jokes / user mentions, kept out of git.
    extra = config["extra_quotes_file"]
    if extra:
        extra = os.path.join(os.path.dirname(os.path.abspath(path)), extra)
        if os.path.exists(extra):
            with open(extra, encoding="utf-8") as f:
                config["quotes"] = config["quotes"] + (yaml.safe_load(f) or [])

    if not config["keywords"] and not config["case_sensitive_keywords"]:
        raise SystemExit("config.yaml needs at least one keyword.")
    return config


def feed_url(categories):
    # arXiv lets you combine categories with '+' in one feed.
    return RSS_BASE + "+".join(categories)


# --------------------------------------------------------------------------- #
# Keyword matching
# --------------------------------------------------------------------------- #
def keyword_regex(keyword, case_sensitive=False):
    """Whole-word match with optional plural 's' and flexible spaces/hyphens.

    'FRB' matches 'FRB' and 'FRBs' but not 'FRBX'; 'PRS' doesn't match inside
    other words; 'fast radio burst' also matches 'Fast-Radio-Bursts'.

    If `keyword` is a list (a 'compound keyword'), then match only if all items in the list
    appear.
    """

    flags = 0 if case_sensitive else re.IGNORECASE
    if type(keyword) == str:
        words = [re.escape(w) for w in keyword.split()]
        body = r"[\s\-]+".join(words)
        body += r"s?"
    if type(keyword) == list:
        # stackoverflow.com/questions/4389644/regex-to-match-string-containing-two-names-in-any-order
        # positive lookahead
        body = r""
        for kw in keyword:
            words = [re.escape(w) for w in kw.split()]
            bi = r"[\s\-]+".join(words)
            body += rf"(?=.*\b{bi}s?\b)"
        body += r".*$"
    # print(body)

    return re.compile(rf"(?<!\w){body}(?!\w)", flags)


def build_keyword_patterns(config):
    """List of (keyword, compiled regex) pairs."""
    patterns = [(k, keyword_regex(k)) for k in config["keywords"]]
    patterns += [(k, keyword_regex(k, case_sensitive=True)) for k in config["case_sensitive_keywords"]]
    return patterns


def get_matching_keywords(text, patterns):
    return [keyword for keyword, regex in patterns if regex.search(text)]


# --------------------------------------------------------------------------- #
# Reading the feed
# --------------------------------------------------------------------------- #
def get_rss_feed(url, retry_delays=(30, 120, 300)):
    """Download the feed with retries, then parse it.

    feedparser.parse(url) never raises on network errors, so we download with
    requests first: then failures raise and the retries actually happen.
    """
    for attempt in range(len(retry_delays) + 1):
        try:
            response = requests.get(url, headers={"User-Agent": "arxiv-to-slack"}, timeout=30)
            response.raise_for_status()
            return feedparser.parse(response.content)
        except requests.RequestException as e:
            if attempt == len(retry_delays):
                logging.error(f"Failed to fetch RSS feed after {attempt + 1} attempts: {e}")
                raise
            wait = retry_delays[attempt]
            logging.warning(f"RSS fetch failed (attempt {attempt + 1}): {e}. Retrying in {wait}s.")
            time.sleep(wait)


def clean_abstract(description):
    # New arXiv descriptions start with "arXiv:2411.01234v1 Announce Type: new Abstract: ..."
    text = re.sub(r"^\s*arXiv:\S+\s+Announce Type:\s*\S+\s*Abstract:\s*", "",
                  description or "", flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def get_authors(entry):
    # The new feed puts all authors in one comma-separated <dc:creator>.
    authors = html.unescape(entry.get("author", "")).replace(" and ", ", ")
    return [a.strip() for a in authors.split(",") if a.strip()]


def get_arxiv_id(entry):
    match = re.search(r"\d{4}\.\d{4,5}", entry.get("id", "") + " " + entry.get("link", ""))
    return match.group(0) if match else entry.get("link", "")


def get_published(entry):
    # e.g. "Tue, 10 Mar 2026"
    if entry.get("published_parsed"):
        return time.strftime("%a, %d %b %Y", entry.published_parsed)
    return "N/A"


def entry_to_paper(entry):
    """Turn a feed entry into a plain dict with the fields we need."""
    return {
        "id": get_arxiv_id(entry),
        "title": re.sub(r"\s+", " ", html.unescape(entry.get("title", ""))).strip(),
        "authors": get_authors(entry),
        "abstract": clean_abstract(entry.get("summary", "")),
        "link": entry.get("link", "").replace("http://", "https://", 1),
        "type": entry.get("arxiv_announce_type", "unknown"),
        "categories": [tag["term"] for tag in entry.get("tags", []) if tag.get("term")],
        "published": get_published(entry),
    }


def find_matching_papers(feed, config, patterns):
    """Return a list of (paper, matched_keywords), skipping duplicates and unwanted types."""
    seen = set()
    matches = [] # [(paper, keywords), ...]
    for entry in feed.entries:
        paper = entry_to_paper(entry)
        if paper["id"] in seen:
            continue
        seen.add(paper["id"])
        if config["announce_types"] and paper["type"] not in config["announce_types"]:
            continue
        keywords = get_matching_keywords(paper["title"] + "\n" + paper["abstract"], patterns)
        if keywords:
            matches.append((paper, keywords))
    return matches


# --------------------------------------------------------------------------- #
# Slack
# --------------------------------------------------------------------------- #
def slack_escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def escape_abstract(paper, header):
    abstract = slack_escape(paper["abstract"])
    room = SLACK_TEXT_LIMIT - len(header) - 1
    if len(abstract) > room:
        abstract = abstract[:room - 1].rsplit(" ", 1)[0] + "…"
    return abstract

def format_authors(authors, max_authors):
    if not authors:
        return "N/A"
    if len(authors) > max_authors:
        return ", ".join(authors[:max_authors]) + " et al."
    return ", ".join(authors)


def format_paper_message(paper, max_authors, keywords, include_abstract=False):
    header = (
        f"*Title* : {slack_escape(paper['title'])}\n"
        f"*Authors* : {slack_escape(format_authors(paper['authors'], max_authors))}\n"
        f"*Published* : {paper['published']}, "
        f"*Type* : {paper['type']}\n"
        f"*Keywords* : {', '.join(keywords)}\n"
        f"*Link* : {paper['link']}\n"
    )
    if include_abstract:
        header += "*Abstract*:\n"
        abstract = escape_abstract(paper, header)
        return header + abstract
    else:
        return header


def format_abstract_message(paper, keywords):
    header = f"*Keywords* : {', '.join(keywords)}\n*Abstract*:\n"
    abstract = escape_abstract(paper, header)
    return header + abstract


def format_keyword_message(keyword, count):
    return (
        f"*Keyword : '{keyword}'* has *{count}* new papers!\n"
        f"See the replies for the full list of papers...\n"
    )

def send_message(client, channel_id, message, thread_ts=None, test_mode=False):
    """Post to Slack, or print when test_mode is on. Returns the message timestamp."""
    if test_mode:
        print(("    ↳ " if thread_ts else "") + message + "\n")
        return "test"
    response = client.chat_postMessage(
        channel=channel_id,
        text=message,
        thread_ts=thread_ts,
        unfurl_links=False,   # no link previews
        unfurl_media=False,
    )
    time.sleep(1.1)  # Slack allows about one message per second per channel
    return response["ts"]


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def parse_args():
    parser = argparse.ArgumentParser(description="Post keyword-matched arXiv papers to Slack.")
    parser.add_argument("--config", default=os.path.join(SCRIPT_DIR, "config.yaml"),
                        help="Path to the YAML config (default: config.yaml next to this script).")
    parser.add_argument("--channel", help="Slack channel ID (default: SLACK_CHANNEL_ID).")
    parser.add_argument("--test-channel", action="store_true",
                        help="Post to the test channel in SLACK_TEST_CHANNEL_ID.")
    parser.add_argument("--test", action="store_true", help="Print messages instead of posting to Slack.")
    parser.add_argument("--no-abstract", action="store_true", help="Don't post abstracts in a thread.")
    parser.add_argument("--force-empty", action="store_true", help="Pretend nothing matched (for testing).")
    parser.add_argument("--log-file", help="Also write the log to this file.")
    return parser.parse_args()


def main():
    args = parse_args()

    handlers = [logging.StreamHandler()]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s - %(levelname)s - %(message)s")

    load_dotenv(os.path.join(SCRIPT_DIR, ".env"))
    config = load_config(args.config)
    channel_id = args.channel or os.environ.get("SLACK_CHANNEL_ID")
    if args.test_channel:
        channel_id = os.environ.get("SLACK_TEST_CHANNEL_ID")
        if not channel_id:
            sys.exit("--test-channel needs SLACK_TEST_CHANNEL_ID to be set.")

    client = None
    if not args.test:
        token = os.environ.get("SLACK_BOT_TOKEN_arxiv")
        if not token or not channel_id:
            sys.exit("Set SLACK_BOT_TOKEN_arxiv and SLACK_CHANNEL_ID (in .env or your environment), "
                     "or use --test to print instead of posting.")
        from slack_sdk import WebClient
        client = WebClient(token=token)

    url = feed_url(config["categories"])
    feed = get_rss_feed(url)

    # arXiv publishes nothing on weekends and holidays: then the feed is empty and we stay quiet.
    if not feed.entries:
        logging.info(f"No announcement today ({url} is empty). Nothing posted.")
        return

    patterns = build_keyword_patterns(config)
    papers = [] if args.force_empty else find_matching_papers(feed, config, patterns)
    logging.info(f"{len(feed.entries)} papers in feed, {len(papers)} matched.")

    if not papers:
        if config["post_when_empty"]:
            message = config["empty_message"]
            if config["quotes"]:
                message += f"\n_{random.choice(config['quotes'])}_"
            send_message(client, channel_id, message, test_mode=args.test)
        return

    # Count papers by keyword
    counts = {} # {keyword : N}
    for paper, keywords in papers:
        # print(keywords, paper['title'])
        logging.debug(f"{keywords}: {paper['title']}")
        for k in keywords:
            if type(k) == list: k = str(k)
            if k in counts:
                counts[k] = counts[k] + 1
            else:
                counts[k] = 1
    for k, v in counts.items():
        logging.info(f"Keyword {k:25} has {v} matches")
    # exit()

    kw_threads = {} # map keywords to slack threads
    postedids  = [] # track posted ids to manage/prevent duplicate posts
    max_papers_per_kw = config["max_papers_per_kw"] if config["max_papers_per_kw"] > 0 else 100000
    for paper, keywords in papers:
        keywords = [str(k) for k in keywords] # normalize compound keywords
        try:
            for k in keywords:
                if counts[k] >= max_papers_per_kw:
                    # start a thread if it doesn't exist
                    if k not in kw_threads:
                        kw_threads[k] = send_message(
                            client,
                            channel_id,
                            format_keyword_message(k, counts[k]),
                            test_mode=args.test
                        )

                    # post the paper to the thread. Papers may be repeated across threads
                    send_message(
                        client,
                        channel_id,
                        format_paper_message(paper, config["max_authors"], keywords, include_abstract=True),
                        thread_ts=kw_threads[k],
                        test_mode=args.test
                    )
                    # don't track ids posted in threads,
                    # to allow papers that match multiple keywords to still get posted in main
                    # when they match a keyword with less than `max_papers_per_kw`
                    # postedids.append(paper['id'])

                    logging.info(f"Posted {paper['id']} to '{k}' thread: {paper['title']}")
                elif counts[k] < max_papers_per_kw:
                    # Send a normal message
                    if paper['id'] not in postedids:
                        message = format_paper_message(paper, config["max_authors"], keywords)
                        thread_ts = send_message(client, channel_id, message, test_mode=args.test)

                        if config["post_abstract"] and not args.no_abstract and paper["abstract"]:
                            send_message(
                                client,
                                channel_id,
                                format_abstract_message(paper, keywords),
                                thread_ts=thread_ts,
                                test_mode=args.test
                            )
                            postedids.append(paper['id'])

                        logging.info(f"Posted {paper['id']}: {paper['title']}")

        except Exception as e:  # one failing paper shouldn't stop the rest
            # Slack errors carry a short code like 'not_in_channel' in e.response.
            reason = e.response.get("error") if hasattr(e, "response") else e
            logging.error(f"Failed to post {paper['id']}: {reason}")


if __name__ == "__main__":
    main()

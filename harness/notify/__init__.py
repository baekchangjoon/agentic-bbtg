from harness.notify.base import register_channel
from harness.notify.github_comment import GithubCommentNotifier
from harness.notify.jsonl_file import JsonlFileNotifier

register_channel("github_comment", GithubCommentNotifier)
register_channel("jsonl_file", JsonlFileNotifier)

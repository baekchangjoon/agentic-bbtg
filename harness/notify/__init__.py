from harness.notify.base import register_channel
from harness.notify.github_comment import GithubCommentNotifier

register_channel("github_comment", GithubCommentNotifier)

import re
import unicodedata

from . import slack
from .abbreviate import short_repo
from .cmd import exec, exec_input, exec_json, merge_pr
from .prs import CHECK_RANK, FILES_PROJECTION, FILES_SELECTION, display_repo
from .pr_menu import ActionResult, ActionSpec, ColumnSpec, Safeguard, TabConfig, age_key, format_age

CHECK_EMOJI = {
	'SUCCESS': '🟢',
	'PENDING': '🟡',
	'EXPECTED': '🟡',
	'SKIPPED': '🟡',
	'FAILURE': '🔴',
	'ERROR': '🔴',
}

# Review state derived from actual reviews (reviewDecision is null when a repo
# does not *require* review, even after someone approves). approved sorts first.
# PARTIAL: approved by someone, but a required review (e.g. a second code-owner
# team) is still missing.
REVIEW_STATE = {
	'APPROVED': ('✅ Approved', 0),
	'PARTIAL': ('🌗 Partly approved', 1),
	'AWAITING': ('⌛ Awaiting review', 2),
	'CHANGES_REQUESTED': ('🔁 Changes requested', 3),
}


# A failed status-check rollup blocks merging (hard block, not a confirm).
def build_failing(pr) -> bool:
	return pr.get('checkStatus') in ('FAILURE', 'ERROR')


# GitHub computes mergeability lazily: UNKNOWN until done (next poll resolves it).
def has_conflicts(pr) -> bool:
	return pr.get('mergeable') == 'CONFLICTING'


def merge_block(pr) -> str | None:
	if has_conflicts(pr):
		return "Conflicts with base branch — cannot merge"
	if build_failing(pr):
		return "Build failing — cannot merge"
	return None


def review_state(pr) -> str:
	states = pr.get('reviews') or []
	if 'CHANGES_REQUESTED' in states:
		return 'CHANGES_REQUESTED'
	if 'APPROVED' in states:
		# Trust GitHub's verdict, not pending requests: owners on one CODEOWNERS
		# line are alternatives, so a leftover request (e.g. a bot listed for
		# automerge) needn't block. reviewDecision null = review not required.
		if pr.get('reviewDecision') == 'REVIEW_REQUIRED':
			return 'PARTIAL'
		return 'APPROVED'
	return 'AWAITING'


def preview(pr) -> str:
	owners = pr.get('pendingOwners') or []
	if review_state(pr) != 'PARTIAL' or not owners:
		return pr['body']
	return f"**Awaiting code owners:** {', '.join('@' + o for o in owners)}\n\n---\n\n{pr['body'] or ''}"


def post_process(prs):
	return sorted(prs, key=lambda pr: REVIEW_STATE[review_state(pr)][1])


def merge(pr):
	merge_pr(pr['repository']['nameWithOwner'], pr['number'])
	return ActionResult.REMOVE


def open_in_browser(pr):
	exec(['gh', 'pr', 'view', '--web', '-R', pr['repository']['nameWithOwner'], str(pr['number'])])
	return ActionResult.KEEP


def copy_url(pr):
	exec_input(['pbcopy'], pr['url'])
	return ActionResult.KEEP


def post_to_slack(pr):
	slack.post_message(f"PR ready for review: <{pr['url']}|{pr['title']}>")
	return ActionResult.KEEP


def fetch_diff(pr):
	return exec(['gh', 'pr', 'diff', str(pr['number']), '-R', pr['repository']['nameWithOwner']])


COMMENTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      comments(first: 100) { nodes { author { login } createdAt body } }
      reviewThreads(first: 100) {
        nodes {
          isResolved
          path
          line
          comments(first: 50) { nodes { author { login } createdAt body } }
        }
      }
    }
  }
}"""


def _comment_md(c) -> str:
	author = (c.get('author') or {}).get('login') or 'ghost'
	return f"**@{author}** · {format_age(c['createdAt'])} ago\n\n{c['body']}"


def fetch_comments(pr) -> str:
	owner, name = pr['repository']['nameWithOwner'].split('/')
	data = exec_json([
		'gh', 'api', 'graphql', '-f', f'query={COMMENTS_QUERY}',
		'-F', f'owner={owner}', '-F', f'name={name}', '-F', f"number={pr['number']}",
	])['data']['repository']['pullRequest']
	sections = []
	for t in sorted(data['reviewThreads']['nodes'], key=lambda t: t['isResolved']):  # unresolved first
		state = '✅ Resolved' if t['isResolved'] else '🧵 Unresolved'
		where = f"{t['path']}:{t['line']}" if t.get('line') else t['path']
		body = '\n\n'.join(_comment_md(c) for c in t['comments']['nodes'])
		sections.append(f"### {state} · `{where}`\n\n{body}")
	for c in data['comments']['nodes']:
		sections.append(f"### 💬 Comment\n\n{_comment_md(c)}")
	return '\n\n---\n\n'.join(sections) or 'No comments.'


# Comment content that carries no objection: images / GIFs, emoji, :shortcodes:.
_NOISE = [
	re.compile(r"!\[[^\]]*\]\([^)]*\)"),  # markdown image (GIFs too)
	re.compile(r"<img\b[^>]*>", re.I),
	re.compile(r"https?://\S+\.(?:gif|png|jpe?g|webp)\S*|https?://\S*(?:giphy|tenor)\.com\S*", re.I),
	re.compile(r":[a-z0-9_+-]+:"),  # :+1: :tada:
]
TRIVIAL = {"", "lgtm", "looks good", "looks good to me", "ship it", "+1", "nice"}


def trivial_comment(body: str) -> bool:
	text = body or ""
	for rx in _NOISE:
		text = rx.sub(" ", text)
	# Drop emoji (So/Sk), modifiers / ZWJ / variation selectors (Mn/Cf/Me).
	text = "".join(ch for ch in text if unicodedata.category(ch) not in ("So", "Sk", "Mn", "Me", "Cf"))
	text = " ".join(text.casefold().split()).strip(" .!")
	return text in TRIVIAL


def concerns(pr) -> int:
	# Comments by others that may hold an objection: in unresolved review
	# threads, or top-level (those can't be resolved). Trivial ones (LGTM,
	# emoji, GIF) and my own don't count.
	me = pr.get('me')
	def objection(c):
		return c['author'] != me and not trivial_comment(c['body'])
	threads = sum(
		any(objection(c) for c in t['comments'])
		for t in pr.get('threads') or [] if not t['resolved']
	)
	return threads + sum(objection(c) for c in pr.get('comments') or [])


# Merging needs a confirm when the PR is unapproved *or* has open concerns —
# comments can hold objections that no review state reflects (an approval can
# predate them), so an approved PR with an open concern is gated too.
def merge_needs_confirm(pr) -> bool:
	return review_state(pr) != 'APPROVED' or concerns(pr) > 0


def merge_descriptor(pr) -> str:
	state = review_state(pr)
	unapproved = 'partly approved' if state == 'PARTIAL' else 'unapproved' if state != 'APPROVED' else None
	if unapproved and concerns(pr):
		return f'{unapproved}, commented-on'
	return unapproved or 'commented-on'


def review_label(pr):
	# Conflicts trump all (need action before anything else); comment count kept.
	if has_conflicts(pr):
		comments = f" 💬 {pr['commentCount']}" if pr.get('commentCount') else ""
		return f"💥 Conflicts{comments}"
	if pr.get('isDraft'):
		return '📝 Draft'
	state = review_state(pr)
	# A talky bubble stands in for "⌛ Awaiting review" once there's discussion:
	# the bubble itself implies the PR is still waiting for approval.
	if state == 'AWAITING' and pr.get('commentCount'):
		return f"💬 {pr['commentCount']}"
	return REVIEW_STATE[state][0]


SEARCH_QUERY = "type:pr state:open author:@me sort:created-desc"

NODE_SELECTION = """
          url
          id
          number
          title
          createdAt
          updatedAt
          body
          state
          isDraft
          mergeable
          reviewDecision
""" + FILES_SELECTION + """
          reviewRequests(first: 20) {
            nodes {
              asCodeOwner
              requestedReviewer {
                ... on Team { slug }
                ... on User { login }
              }
            }
          }
          comments(last: 30) {
            totalCount
            nodes { body author { login } }
          }
          reviewThreads(first: 20) {
            totalCount
            nodes {
              isResolved
              comments(first: 5) { nodes { body author { login } } }
            }
          }
          latestOpinionatedReviews(last: 20) {
            nodes {
              state
            }
          }
          repository {
            nameWithOwner
            name
          }
          commits(last: 1) {
            nodes {
              commit {
                oid
                statusCheckRollup {
                  state
                }
              }
            }
          }
"""

JQ_PROJECTION = """
.data.viewer.login as $me
| [.data.created.edges[].node | {
   me: $me,
   comments: [.comments.nodes[] | {body, author: .author.login}],
   threads: [.reviewThreads.nodes[] | {resolved: .isResolved, comments: [.comments.nodes[] | {body, author: .author.login}]}],
   id: .id,
   url: .url,
   number: .number,
   state: .state,
   isDraft: .isDraft,
   mergeable: .mergeable,""" + FILES_PROJECTION + """
   reviewDecision: .reviewDecision,
   pendingOwners: [.reviewRequests.nodes[] | select(.asCodeOwner) | .requestedReviewer | (.slug // .login)],
   commentCount: (.comments.totalCount + .reviewThreads.totalCount),
   reviews: [.latestOpinionatedReviews.nodes[].state],
   repository: { nameWithOwner: .repository.nameWithOwner, name: .repository.name },
   createdAt: .createdAt,
   title: .title,
   body: .body,
   headSha: .commits.nodes[0].commit.oid,
   checkStatus: .commits.nodes[0].commit.statusCheckRollup.state
}]"""

TAB = TabConfig(
	name="Created",
	title="My open PRs",
	alias="created",
	search_query=SEARCH_QUERY,
	search_first=20,  # threads × comments per PR make this the costly block
	node_selection=NODE_SELECTION,
	jq_projection=JQ_PROJECTION,
	post_process=post_process,
	actions=[
		ActionSpec(
			key="m",
			label="Merge",
			handler=merge,
			block=merge_block,
			safeguard=Safeguard(
				when=merge_needs_confirm,
				descriptor=merge_descriptor,
			),
		),
		ActionSpec(
			key="o",
			label="Open in browser",
			handler=open_in_browser,
			breadcrumb=lambda pr: f"Opened #{pr['number']} in browser",
		),
		ActionSpec(
			key="c",
			label="Copy URL",
			handler=copy_url,
			breadcrumb=lambda pr: f"Copied #{pr['number']} URL to clipboard",
		),
		# Only offered when both Slack env vars are set; absent otherwise.
		*([ActionSpec(key="p", label="Post to Slack", handler=post_to_slack)]
		  if slack.enabled() else []),
	],
	status_bar=preview,
	columns=[
		ColumnSpec(
			key="checks",
			label="✓",
			width=2,
			render=lambda pr: CHECK_EMOJI.get(pr["checkStatus"], "❔"),
			sort_key=lambda pr: CHECK_RANK.get(pr["checkStatus"]),
		),
		ColumnSpec(
			key="ref",
			label="Ref",
			width=None,
			render=lambda pr: f"{short_repo(display_repo(pr))}#{pr['number']}",
			sort_key=lambda pr: (short_repo(display_repo(pr)), pr['number']),
		),
		ColumnSpec(
			key="age",
			label="Age",
			width=6,
			render=lambda pr: format_age(pr["createdAt"]),
			sort_key=lambda pr: age_key(pr["createdAt"]),
		),
	],
	pr_label=lambda pr: pr['title'],
	idle_label=review_label,
	diff_fetch=fetch_diff,
	comments_fetch=fetch_comments,
	has_comments=lambda pr: bool(pr.get('commentCount')),
	state_signature=lambda pr: (pr['checkStatus'], review_state(pr), pr.get('isDraft'), pr.get('commentCount'), concerns(pr), has_conflicts(pr), tuple(pr.get('pendingOwners') or ())),
)

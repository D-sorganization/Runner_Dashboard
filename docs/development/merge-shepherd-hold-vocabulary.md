# Merge-shepherd owner-hold vocabulary (FC-028, #5369)

One canonical list of the words an owner or Barb writes to keep a PR out of the
merge queue, and the words that lift the hold. Two gates read it, so a phrase
recognized by one is recognized by the other:

| Gate                   | Entry point                                                          | What it decides                                           |
| ---------------------- | -------------------------------------------------------------------- | --------------------------------------------------------- |
| Auto-arm worker        | `auto_arm_contract.body_hold_phrase`                                 | refuse to arm a PR whose body carries a hold              |
| Merge shepherd requeue | `coordination.merge_shepherd_requeue._has_owner_unarmed_instruction` | refuse to requeue a PR whose owner comment carries a hold |

The list itself lives in `backend/coordination/merge_shepherd_holds.py`
(`OWNER_HOLD_PHRASES`, `OWNER_HOLD_RELEASE_PHRASES`); change it there, never in a
caller.

## Hold phrases

Declarative phrases state the merge decision outright and hold anywhere in prose:

- `do not merge`
- `don't merge`
- `don’t merge`
- `not ready to merge`
- `leave unarmed`
- `stay unarmed`
- `keep unarmed`
- `remain unarmed`
- `deliberately unarmed`
- `intentionally unarmed`
- `leave this pr unarmed` (matches `leave this PR unarmed`, case-insensitively)
- `do not re-arm`
- `do not enqueue`
- `do not auto-merge`

Imperative phrases hold in pull-request descriptions only in a directive
position — line start (including markdown list bullets, checkboxes, emphasis,
and `@mention` prefixes), after sentence punctuation, after `please`/`kindly`,
or after a short `Label:` prefix — so prose that quotes the vocabulary is not a
hold. In owner and Barb comments, any un-negated imperative match holds (failing
closed), while a negator directly governing the hold phrase (or separated only
by a closed set of link words, as in `no longer on hold`,
`Nothing is on hold anymore` or `not a directive to hold this PR`) stays
non-holding — an unrelated earlier negation in the same clause (`If CI is not
green hold this`, `Not ready yet hold`) does not cancel the hold — and a noun
use after a determiner (`The hold this PR had is lifted`) is not a hold. Inline
markdown emphasis (such as `do **not** merge` or `**On hold**`) is stripped
before matching, `on-hold` matches `on hold`, and each space in a phrase also
matches a run of spaces or a single line break (`do  not merge`, `Do not` then
`merge` on the next line):

- `hold this`
- `hold it`
- `hold off`
- `hold, please`
- `hold please`
- `on hold`
- `hold the merge`
- `hold merging`
- `pause merge`
- `pause the merge`
- `stop the merge`
- `wait for me`

In owner and Barb comments a bare un-negated `hold`, `holding`, `holds` or
`held` holds wherever it sits, so plain owner language such as `hold`, `Hold.`,
`Please hold until Monday`, `Holding this for now`, `Let's hold`, `OK, hold`,
`I'm holding this PR`, `LGTM but hold`, `Owner hold`, `Barb holds this PR` or
`This PR is held` fails closed (#5369 reviews 6510229308 and 6510308574, and the
third-person probe on `900138d4`). It does not hold when its clause negates it
(`Nothing is on hold anymore`) or when a determiner makes it a noun
(`The hold this PR had is lifted`); a spaced dash ends a clause, so
`Not yet - hold` still holds. Pull-request descriptions keep the named phrases
only, so author prose such as `Hold on while the CI run finishes` is not a hold
(#5108).

The requeue gate additionally reads the arming verbs `do not arm`,
`don't arm`, `do not requeue`, `don't requeue` and their curly-apostrophe
spellings. They are not part of the auto-arm body vocabulary because an author
handoff line ("Do not arm (this head)") is not an owner hold (#4931).

## Code spans are prose, not directives

A hold phrase quoted in markdown code is documentation, not an instruction. The
`strip_markdown_code` helper in `backend/coordination/merge_shepherd_holds.py`
removes fenced blocks and paired inline code spans, and every pull-request body is
read through it before either gate matches a phrase (#5108). So a PR description
that tabulates the vocabulary — `` `do not merge` ``, `` `keep unarmed` `` — is not
a hold, and neither is the same text inside a fenced block. Unpaired backticks are
kept, so a malformed span fails closed. An owner or Barb comment is still read as
written: words there are the owner's own instruction even inside a code span.

## Ambiguous owner language fails closed

An owner or Barb comment that hedges the merge decision holds the PR until it is
released: `maybe hold`, `not sure we should merge yet`, `might hold off until the
audit lands`, `perhaps pause the merge`. The hedge must be about the merge
decision, so `hmm, let me look`, `This PR might affect merge throughput.` and a
third-person forecast such as `This might merge today` are not holds. Ambiguity
is read only in comments from the owner or Barb login, and only in comments — a
hedged pull-request description is author text and is not a hold.

## Release phrases

A hold is lifted only by a later word from the same authority:

- `retry authorized`
- `requeue authorized`
- `owner unblock approved`

An owner approval, an owner unblock, or a ready-for-review event at least as new
as the hold also releases it, and `do-not-merge` / `needs-canonical-model` keep
the hold in force regardless. The release words themselves are
`OWNER_HOLD_RELEASE_PHRASES` in `backend/coordination/merge_shepherd_holds.py`.

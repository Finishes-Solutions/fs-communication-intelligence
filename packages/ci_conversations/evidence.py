"""A narrow, versioned Relay contract. Private wording stays in Communication Intelligence."""

import re
from typing import Any

from ci_processing.classification import ClassificationResult

_CHANGE = re.compile(
    r"\b(change order|co[- #]*\d+|extra|additional|second|out of scope|unplanned|"
    r"signature later|without approval|approval later|not approved|unsigned|not signed|"
    r"already billed|work started|pending approval|before approval)\b",
    re.I,
)
_DIRECT = re.compile(
    r"\b(go ahead|proceed|start|do the work|install|add|perform|move forward|"
    r"go do|complete the|build|order the|go (?:and )?do it|get it done)\b",
    re.I,
)
_CAUTION = re.compile(
    r"\b(do not|don['\u2019]t|never|not to|hold off|stop|cancel|wait for|if|training|"
    r"example|hypothetical|quote|estimate only|proposal only|would|could|should we|"
    r"did (they|you)|said to|told (them|him|her)|already approved|no additional|"
    r"not authorized to proceed|we discussed|has been approved|was approved)\b|[?\"“”]",
    re.I,
)
_TOPIC = re.compile(
    r"\b(drain|plumbing|concrete|roof|electrical|permit|design|engineering|architect|"
    r"demolition|grading|foundation|hvac|door|wall|sprinkler|paving|sewer|pipe|window|flooring|"
    r"framing|excavation|landscaping|lighting|signage|painting|tile|insulation|fence|"
    r"masonry|steel|drywall|cabinet|countertop|driveway|parking|sidewalk)s?\b",
    re.I,
)
_CODE = re.compile(r"\b(?!(?:CO|RISK)-)[A-Z][A-Z0-9]{1,12}-\d{2,9}\b", re.I)
_REF = re.compile(r"\b(?:CO|change order)[ #:-]*(\d{1,8})\b", re.I)


_RISK = re.compile(r"\b(?:R[-#]|risk[ #:-]+(?:R-)?)0*(\d{1,8})\b", re.I)
_CLOSED = re.compile(
    r"\b(?:R[-#]|risk[ #:-]+(?:R-)?)0*(\d{1,8})\s+(?:is|was|has been) "
    r"(?:(?:now|fully|finally) )?(?:resolved|closed|fixed)(?=[ \t]*(?:[.!]|\n|$))",
    re.I,
)
_APPROVED = re.compile(
    r"\b(?:CO|change order)[ #:-]*(\d{1,8})\s+(?:is|was|has been) "
    r"(?:(?:now|fully|finally) )?(?:approved|signed|executed)(?=[ \t]*(?:[.!]|\n|$))",
    re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:not|no|never|cannot|can.t|isn.t|wasn.t|hasn.t|unlikely|unresolved|unapproved|"
    r"haven.t|pending|if|unless|until|when|but|except|still|only|partly|partially|"
    r"think|guess|appears?|seems?|maybe|might|could|would|should|hope|whether|"
    r"false|incorrectly|prematurely|unlikely|rumor|speculat\w*|tell|pretend|suppose|allegedly|reported(?:ly)?|said|says|reopen\w*|mistake|incorrect|correction|wrong|"
    r"premature|dispute\w*|rejected|cancel\w*|withdrawn|revoked|training|hypothetical|"
    r"ignore|disregard|retract\w*|neither|unconfirmed|unverified|example|assum\w*|believe|waiting|outstanding|remaining|blocked|however)\b|[?\"“”]",
    re.I,
)
_PROGRESS = re.compile(
    r"\b(?:resolved|closed|fixed|approved|signed|issued|cleared|delayed|blocked|"
    r"reopened|rejected|denied|completed|pending|outstanding)\b",
    re.I,
)


def facts(
    parts: list[str], answer: ClassificationResult, *, speech: int | None = None
) -> dict[str, Any] | None:
    """Send bounded references, never a model summary or quotation.

    For meetings only verbatim speech can establish a resolution or a directive.
    Supplied notes can still point a reviewer to an issue or contradict the speech.
    """
    title, *passages = parts
    flagged = "project_risk" in answer.yes_labels()
    context = "\n".join(parts)
    refs = {str(int(v)) for v in _REF.findall(context)}
    risks = {str(int(v)) for v in _RISK.findall(context)}
    codes = sorted({c.upper() for c in _CODE.findall(context)})
    topics = sorted({t.lower() for t in _TOPIC.findall(context)})
    hits = [i for i, p in enumerate(passages) if _CHANGE.search(p)]
    progress = bool(_PROGRESS.search(context))
    if not (hits or flagged or risks or (progress and (refs or topics))):
        return None
    seq = next((i for i in hits if _DIRECT.search(passages[i])), hits[0] if hits else 0)
    passage = passages[seq]
    caution = bool(_CAUTION.search(passage) or _CAUTION.search(title))
    if (
        caution
        and not flagged
        and not risks
        and not refs
        and re.search(
            r"\b(training|hypothetical|example|do not|don['\u2019]t|never|cancel)\b", passage, re.I
        )
    ):
        return None
    hints = list(dict.fromkeys(codes + list(answer.properties)))
    ambiguous = (
        len(codes) > 1
        or len(answer.properties) > 1
        or len(refs) > 1
        or len(risks) > 1
        or "0" in refs
        or "0" in risks
        or len(hints) > 12
        or any(len(h) > 120 for h in hints)
    )
    body = "\n".join(passages[:speech])
    # A naked 'done', a quoted question, or an AI recap cannot close a risk.
    proof = None
    if not ambiguous and not _UNCERTAIN.search(context) and not flagged and len(codes) == 1:
        if risks and _CLOSED.search(body):
            proof = "resolved"
        elif refs and _APPROVED.search(body):
            proof = "approved"
    direction = bool(
        len(hits) == 1
        and (speech is None or seq < speech)
        and _DIRECT.search(passage)
        and not caution
        and not ambiguous
        and not risks
    )
    kind = "direction" if direction else "review"
    if proof:
        kind = "resolution"
    elif not direction and (risks or (progress and (refs or topics))):
        kind = "update"
    return {
        "schema": 2,
        "kind": kind,
        "topics": topics,
        "order": next(iter(refs)) if len(refs) == 1 else None,
        "risk": next(iter(risks)) if len(risks) == 1 else None,
        "proof": proof,
        "hints": [h for h in hints[:12] if len(h) <= 120],
        "seq": seq,
        "ambiguous": ambiguous,
    }

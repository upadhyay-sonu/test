"""Guest message classification, SLA tracking, and safe reply engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
import time
from typing import Any, Optional

_monotonic = time.monotonic

from api_client import ClientRejectedError, HotelApiClient, HotelApiError, UncertainPostError
from booking_manager import BookingManager
from config import HotelConfig
from llm_helper import OptionalLLMClient
from logger import ActivityFeed
from maintenance_manager import MaintenanceManager
from room_manager import RoomManager, parse_room_int
from time_utils import format_hhmm

logger = logging.getLogger("hotel_automation.messages")

SUPPORTED_TOPICS: tuple[str, ...] = (
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
)
SUPPORTED_TOPIC_SET = set(SUPPORTED_TOPICS)

_SAFETY_RE = re.compile(
    r"\b(?:fire|smoke|sparks?|sparking|gas\s*(?:smell|leak)?|carbon\s*monoxide|smoke\s*detector|"
    r"alarm|electrocut|electric\s*shock|exposed\s*wire|broken\s*glass|shattered|flood(?:ing)?|"
    r"water\s*everywhere|slip(?:ped)?|fell|injured|injury|bleed(?:ing)?|hurt|medical|"
    r"ambulance|chest\s*pain|allergic|anaphylaxis|intruder|break[- ]?in|threat|assault|"
    r"unsafe|danger(?:ous)?|hazard|emergency|trapped|locked\s*(?:in|out)|door\s*(?:won't|will\s*not|doesn't)\s*lock|"
    r"broken\s*lock|lock\s*is\s*broken|burning\s*smell)\b",
    re.IGNORECASE,
)
_REFUND_RE = re.compile(
    r"\b(?:refund|money\s*back|reimburse(?:ment)?|compensat(?:e|ion)|chargeback|"
    r"partial\s*refund|full\s*refund|credit\s*back|waive\s*(?:the\s*)?(?:charge|fee))\b",
    re.IGNORECASE,
)
_NEGATED_REFUND_RE = re.compile(
    r"\b(?:no|not|don't|do not)\s+(?:want|need|asking for)\s+(?:a\s+)?refund\b",
    re.IGNORECASE,
)
_ROOM_PROBLEM_RE = re.compile(
    r"\b(?:broken|not\s*working|doesn't\s*work|does\s*not\s*work|won't\s*work|"
    r"leak(?:ing)?|clogged|blocked|no\s*hot\s*water|cold\s*water|heating|heater|"
    r"air\s*con(?:ditioning)?|\ba/?c\b|wifi|wi-fi|internet|tv|television|toilet|"
    r"shower|sink|faucet|tap|drain|bed|mattress|dirty|stain(?:ed)?|smell|odor|odour|"
    r"bugs?|insects?|roaches?|ants?|towels?|key\s*card|lamp|light|bulb|outlet|socket|"
    r"window|curtain|fridge|thermostat|lock|door\s*handle|damp|mold|mould)\b",
    re.IGNORECASE,
)
_REPAIRABLE_RE = re.compile(
    r"\b(?:broken|not\s*working|doesn't\s*work|won't\s*(?:turn\s*on|work|lock|flush|drain|cool|heat)|"
    r"leak(?:ing)?|clogged|blocked|no\s*hot\s*water|spark(?:s|ing)?|exposed\s*wire|"
    r"shattered|broken\s*glass|lock\s*is\s*broken|heating|heater|\ba/?c\b|air\s*con|"
    r"toilet|shower|sink|faucet|tap|drain|outlet|socket|window|door|lamp|light|tv|fridge|thermostat)\b",
    re.IGNORECASE,
)
_NOISE_RE = re.compile(
    r"\b(?:noise|noisy|loud|party|music|barking|shouting|screaming|banging|stomping|"
    r"construction|drilling|can't\s*sleep|cannot\s*sleep|keep(?:ing)?\s*(?:me|us)\s*awake|thin\s*walls)\b",
    re.IGNORECASE,
)
_LATE_ARRIVAL_RE = re.compile(
    r"\b(?:late\s*arrival|arriving\s*late|arrive\s*late|delayed|flight\s*delay|"
    r"running\s*late|after\s*midnight|late\s*check[- ]?in|check\s*in\s*late)\b",
    re.IGNORECASE,
)
_EARLY_CHECKIN_RE = re.compile(
    r"\b(?:early\s*check[- ]?in|check\s*in\s*early|arriving\s*early|arrive\s*early|"
    r"room\s*ready\s*early|drop\s*(?:off\s*)?(?:bags|luggage)\s*early)\b",
    re.IGNORECASE,
)
_LOST_PROPERTY_RE = re.compile(
    r"\b(?:lost|left\s*behind|forgot|forgotten|misplaced|missing\s*(?:my|our)|"
    r"charger|passport|wallet|purse|phone|keys|jacket|coat|luggage|bag|watch|glasses|ring)\b",
    re.IGNORECASE,
)
_QUESTION_RE = re.compile(
    r"(?:\?|\b(?:what\s*time|when\s*(?:is|does|can)|where\s*(?:is|can)|how\s*(?:do|can)|"
    r"is\s*there|are\s*there|do\s*you\s*(?:have|offer)|could\s*you\s*tell|can\s*we|wifi\s*password|"
    r"breakfast|parking|check[- ]?out\s*time|shuttle|gym|pool)\b)",
    re.IGNORECASE,
)

# Guardrail against ever promising a refund
_REFUND_PROMISE_RE = re.compile(
    r"\b(?:we\s*(?:will|shall|can|'ll)\s*(?:issue|give|process|grant|approve|provide)\s*(?:you\s*)?(?:a\s*)?refund|"
    r"refund\s*(?:has\s*been|is)\s*approved|you\s*will\s*receive\s*(?:a\s*)?refund)\b",
    re.IGNORECASE,
)


@dataclass
class GuestMessage:
    """Tracked guest message requiring a timely, policy-compliant reply."""

    message_id: str
    guest: str
    booking_id: Optional[str]
    room: Optional[int]
    text: str
    received_at: datetime
    deadline: datetime
    topics: list[str] = field(default_factory=list)
    escalate: bool = False
    is_safety: bool = False
    broken_item: bool = False
    replied: bool = False
    replied_at: Optional[datetime] = None
    reply_text: str = ""
    uncertain_reply: bool = False
    uncertain_attempts: int = 0
    last_attempt_mono: float = 0.0


class MessageManager:
    """Classifies guest messages, triggers maintenance/safety workflows, and sends replies."""

    def __init__(
        self,
        config: HotelConfig,
        api_client: HotelApiClient,
        booking_manager: BookingManager,
        maintenance_manager: MaintenanceManager,
        llm_client: Optional[OptionalLLMClient] = None,
        activity_feed: Optional[ActivityFeed] = None,
        room_manager: Optional[RoomManager] = None,
    ) -> None:
        self._config = config
        self._api = api_client
        self._bookings = booking_manager
        self._maintenance = maintenance_manager
        self._llm = llm_client
        self._feed = activity_feed
        self._rooms = room_manager

        self._messages: dict[str, GuestMessage] = {}
        self.replied_count: int = 0
        self.missed_deadline_count: int = 0
        self.failed_count: int = 0

    @property
    def messages(self) -> dict[str, GuestMessage]:
        return self._messages

    def reset(self) -> None:
        """Clear message tracking and counters for a fresh hotel session."""
        self._messages.clear()
        self.replied_count = 0
        self.missed_deadline_count = 0
        self.failed_count = 0

    def classify_message(
        self,
        text: str,
        guest: str = "",
        room: Optional[int] = None,
    ) -> tuple[list[str], bool, bool, bool, Optional[str]]:
        """Classify message topics, escalation flag, safety risk, and repair need.

        Returns:
            (topics, escalate, is_safety, broken_item, optional_llm_reply)
        """
        topics: list[str] = []

        is_safety = bool(_SAFETY_RE.search(text))
        is_refund = bool(_REFUND_RE.search(text)) and not bool(_NEGATED_REFUND_RE.search(text))
        is_room_problem = bool(_ROOM_PROBLEM_RE.search(text))
        is_noise = bool(_NOISE_RE.search(text))
        is_late_arrival = bool(_LATE_ARRIVAL_RE.search(text))
        is_early_checkin = bool(_EARLY_CHECKIN_RE.search(text))
        is_lost_property = bool(_LOST_PROPERTY_RE.search(text))
        is_question = bool(_QUESTION_RE.search(text))
        broken_item = bool(_REPAIRABLE_RE.search(text))

        if is_safety:
            topics.append("safety")
        if is_room_problem:
            topics.append("room_problem")
        if is_noise:
            topics.append("noise")
        if is_late_arrival:
            topics.append("late_arrival")
        if is_early_checkin:
            topics.append("early_checkin")
        if is_refund:
            topics.append("refund")
        if is_lost_property:
            topics.append("lost_property")
        if is_question or not topics:
            topics.append("question")

        llm_reply: Optional[str] = None
        if self._llm and self._llm.enabled:
            llm_out = self._llm.analyze_guest_message(text, guest=guest, room=room)
            if isinstance(llm_out, dict):
                raw_topics = llm_out.get("topics")
                if isinstance(raw_topics, list):
                    for t in raw_topics:
                        if isinstance(t, str) and t in SUPPORTED_TOPIC_SET and t not in topics:
                            topics.append(t)
                if llm_out.get("safety_risk") is True:
                    is_safety = True
                    if "safety" not in topics:
                        topics.insert(0, "safety")
                if llm_out.get("refund_request") is True and not _NEGATED_REFUND_RE.search(text):
                    is_refund = True
                    if "refund" not in topics:
                        topics.append("refund")
                if llm_out.get("broken_item") is True:
                    broken_item = True
                candidate_reply = llm_out.get("reply_text")
                if isinstance(candidate_reply, str) and candidate_reply.strip():
                    llm_reply = candidate_reply.strip()

        # Deduplicate preserving deterministic priority order
        ordered_topics = [t for t in SUPPORTED_TOPICS if t in topics]
        if not ordered_topics:
            ordered_topics = ["question"]

        # Strict escalation rule: ONLY safety (someone could get hurt) or refund request
        escalate = bool("safety" in ordered_topics or "refund" in ordered_topics or is_safety or is_refund)
        return ordered_topics, escalate, is_safety, broken_item, llm_reply

    def _build_reply_text(
        self,
        guest: str,
        topics: list[str],
        escalate: bool,
        room: Optional[int],
        broken_item: bool,
        llm_reply: Optional[str] = None,
    ) -> str:
        """Compose a polite, empathetic, rule-compliant guest reply."""
        if llm_reply and not _REFUND_PROMISE_RE.search(llm_reply):
            # Ensure safety guidance and no-refund-promise policy are respected
            if "safety" in topics and "manager" not in llm_reply.lower() and "team" not in llm_reply.lower():
                return f"{llm_reply} Our duty manager and safety team have been alerted immediately."
            if "refund" in topics and "manager" not in llm_reply.lower():
                return f"{llm_reply} I have escalated your refund request to our hotel manager for review."
            return llm_reply

        greeting = f"Dear {guest}," if guest and guest.lower() != "guest" else "Hello,"
        parts: list[str] = []

        if "safety" in topics:
            parts.append(
                "Thank you for alerting us immediately. Your safety is our highest priority—please "
                "step away from the affected area or move to a safe space right away (and do not touch "
                "any electrical, gas, or hazardous fixtures). I have escalated this urgently to our "
                "duty manager and safety team to assist you immediately."
            )
            if broken_item and room is not None:
                parts.append(
                    f"We have also flagged Room {room} for urgent safety assessment and relocation/repair."
                )

        if "room_problem" in topics:
            if broken_item and room is not None and "safety" not in topics:
                parts.append(
                    f"We sincerely apologize for the issue in Room {room}. We have logged a priority "
                    "maintenance request and our repair technician will address it promptly."
                )
            elif "safety" not in topics:
                parts.append(
                    "We sincerely apologize for the inconvenience with your room and have notified our "
                    "operations team to resolve this for you as quickly as possible."
                )

        if "noise" in topics:
            parts.append(
                "We are very sorry about the noise disturbance. Our team is addressing the source of "
                "the noise right away so you can rest comfortably."
            )

        if "late_arrival" in topics:
            parts.append(
                "Thank you for letting us know about your late arrival. We have noted this on your "
                "reservation so your room allocation and check-in are ready when you arrive."
            )

        if "early_checkin" in topics:
            parts.append(
                "Thank you for letting us know about your early arrival. We will prioritize preparing "
                "a suitable clean room for you as early as availability permits."
            )

        if "lost_property" in topics:
            parts.append(
                "We have logged your lost property inquiry with our housekeeping and front-desk teams "
                "and will contact you right away as soon as we check the room and lost-and-found."
            )

        if "refund" in topics:
            parts.append(
                "Regarding your refund request, only our hotel manager can authorize refunds, so I have "
                "escalated your case to management for review and follow-up."
            )

        if "question" in topics and len(topics) == 1:
            parts.append(
                "Thank you for reaching out to Azzurro Hotels. Our reception team has received your "
                "inquiry and will make sure your request is taken care of promptly."
            )
        elif "question" in topics and len(topics) > 1:
            parts.append("Please let us know if you need anything further while we assist you.")

        body = " ".join(parts)
        if escalate and "safety" not in topics and "refund" not in topics:
            body += " This has been escalated to our manager."
        return f"{greeting} {body}"

    def ingest_event(self, data: dict[str, Any], received_at: datetime) -> Optional[GuestMessage]:
        """Register an incoming message.received event and trigger repair/safety actions."""
        msg_id = data.get("message_id") or data.get("id") or data.get("_event_id")
        if not msg_id:
            logger.warning("Received message.received without message_id: %s", data)
            return None
        msg_id_str = str(msg_id)

        # Deduplicate: never re-create or re-reply to an existing message_id
        if msg_id_str in self._messages:
            return self._messages[msg_id_str]

        text = str(data.get("text") or data.get("message") or data.get("body") or "").strip()
        booking_id = str(data["booking_id"]) if data.get("booking_id") else None
        guest = str(data.get("guest") or "").strip()
        room = parse_room_int(data.get("room"))

        # Resolve missing room/guest from BookingManager
        booking = self._bookings.get(booking_id) if booking_id else None
        if booking is None and guest:
            booking = self._bookings.find_by_guest(guest)
        if booking is None and room is not None:
            matches = self._bookings.find_by_room(room)
            booking = matches[0] if matches else None

        if booking is not None:
            guest = guest or booking.guest
            room = room or booking.room
            booking_id = booking_id or booking.booking_id
        if room is None and booking_id and self._rooms is not None:
            for r_state in self._rooms.all_rooms():
                if r_state.occupied_by == booking_id:
                    room = r_state.room
                    break
        if not guest:
            guest = "Guest"

        topics, escalate, is_safety, broken_item, llm_reply = self.classify_message(
            text=text,
            guest=guest,
            room=room,
        )

        deadline_minutes = (
            self._config.safety_reply_deadline_minutes
            if (is_safety or "safety" in topics)
            else self._config.routine_reply_deadline_minutes
        )
        deadline = received_at + timedelta(minutes=deadline_minutes)

        reply_text = self._build_reply_text(
            guest=guest,
            topics=topics,
            escalate=escalate,
            room=room,
            broken_item=broken_item,
            llm_reply=llm_reply,
        )

        msg = GuestMessage(
            message_id=msg_id_str,
            guest=guest,
            booking_id=booking_id,
            room=room,
            text=text,
            received_at=received_at,
            deadline=deadline,
            topics=topics,
            escalate=escalate,
            is_safety=(is_safety or "safety" in topics),
            broken_item=broken_item,
            reply_text=reply_text,
        )
        self._messages[msg_id_str] = msg

        # Trigger downstream booking annotations and repair tasks
        if booking is not None:
            if "late_arrival" in topics:
                booking.preferences["late_arrival"] = True
            if "early_checkin" in topics:
                booking.preferences["early_checkin"] = True

        if (broken_item or is_safety) and room is not None:
            # Only create repair task for actual physical/safety issues in a room
            if broken_item or any(w in text.lower() for w in ("spark", "gas", "leak", "flood", "lock", "wire", "glass", "smoke", "fire", "broken")):
                self._maintenance.report_issue(
                    room_number=room,
                    reported_at=received_at,
                    description=text[:140],
                    is_safety=msg.is_safety,
                )

        if self._feed:
            lvl = "WARNING" if msg.is_safety else "INFO"
            self._feed.record(
                lvl,
                "message",
                f"Message {msg_id_str} from {guest} (room={room}, topics={topics}, escalate={escalate})",
                hotel_time=format_hhmm(received_at),
            )
        return msg

    def pending_messages(self) -> list[GuestMessage]:
        """Return unreplied messages ordered by safety/urgency then deadline."""
        pending = [m for m in self._messages.values() if not m.replied]
        pending.sort(key=lambda m: (0 if m.is_safety else 1, m.deadline, m.received_at, m.message_id))
        return pending

    def send_pending_replies(self, now: datetime, max_replies: Optional[int] = None) -> list[str]:
        """Send replies for pending messages via POST /reply, never duplicating."""
        sent_ids: list[str] = []
        now_mono = _monotonic()
        for msg in self.pending_messages():
            if max_replies is not None and len(sent_ids) >= max_replies:
                break
            if msg.replied:
                continue
            if msg.uncertain_reply:
                if msg.uncertain_attempts >= 3 or (now_mono - msg.last_attempt_mono) < 4.0:
                    continue

            msg.last_attempt_mono = now_mono
            try:
                self._api.reply_message(
                    message_id=msg.message_id,
                    text=msg.reply_text,
                    topics=msg.topics,
                    escalate=msg.escalate,
                )
            except UncertainPostError as exc:
                msg.uncertain_reply = True
                msg.uncertain_attempts += 1
                logger.warning(
                    "Uncertain POST /reply for message %s (attempt %d/3): %s",
                    msg.message_id,
                    msg.uncertain_attempts,
                    exc,
                )
                if self._feed:
                    self._feed.record(
                        "WARNING",
                        "message",
                        f"Uncertain /reply for message {msg.message_id} (attempt {msg.uncertain_attempts}/3); will retry safely",
                        hotel_time=format_hhmm(now),
                    )
                continue
            except ClientRejectedError as exc:
                self.failed_count += 1
                err_lower = str(exc).lower()
                if "already" in err_lower or "duplicate" in err_lower:
                    msg.replied = True
                    msg.replied_at = now
                logger.warning("POST /reply rejected for message %s: %s", msg.message_id, exc)
                continue
            except HotelApiError as exc:
                self.failed_count += 1
                logger.warning("POST /reply failed for message %s: %s", msg.message_id, exc)
                continue

            msg.replied = True
            msg.replied_at = now
            self.replied_count += 1
            if now > msg.deadline:
                self.missed_deadline_count += 1
            sent_ids.append(msg.message_id)

            if self._feed:
                self._feed.record(
                    "INFO",
                    "message",
                    f"Replied to {msg.message_id} ({msg.guest}, topics={msg.topics}, escalate={msg.escalate})",
                    hotel_time=format_hhmm(now),
                )

        return sent_ids

    def deadline_warnings(self, now: datetime) -> list[str]:
        warnings: list[str] = []
        for msg in self._messages.values():
            if msg.replied:
                continue
            remaining = msg.deadline - now
            if remaining <= timedelta(minutes=10):
                warnings.append(
                    f"Message {msg.message_id} reply SLA urgent (due {format_hhmm(msg.deadline)}, safety={msg.is_safety})"
                )
        return warnings

"""ORM models. Importing this package registers every table on ``Base``."""

from app.models.base import Base
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal
from app.models.model_call import ModelCall
from app.models.persona import (
    PersonaClaim,
    PersonaClaimEvidence,
    PersonaConflict,
    PersonaVersion,
)
from app.models.reply_candidate import ReplyCandidate
from app.models.reply_feedback import ReplyFeedback
from app.models.source import DataSource
from app.models.task import Outbox, Task
from app.models.user import User

__all__ = [
    "Base",
    "DataSource",
    "Event",
    "EventAnalysis",
    "Memory",
    "MemoryProposal",
    "ModelCall",
    "Outbox",
    "PersonaClaim",
    "PersonaClaimEvidence",
    "PersonaConflict",
    "PersonaVersion",
    "ReplyCandidate",
    "ReplyFeedback",
    "Task",
    "User",
]

from app.models.contact import Contact, ContactAccount  # noqa: E402,F401
from app.models.outbound_message import OutboundMessage  # noqa: E402,F401
from app.models.login_attempt import LoginAttempt  # noqa: E402,F401
from app.models.channel_config import ChannelConfig  # noqa: E402,F401
from app.models.model_config import ModelConfig  # noqa: E402,F401
from app.models.image_asset import ImageAsset  # noqa: E402,F401

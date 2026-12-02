import asyncio
import logging
import threading
import time
from enum import Enum, StrEnum
from typing import Optional, Dict, List, Any
from abc import ABC, abstractmethod
from pydantic import BaseModel, Field
from optics_framework.common.logging_config import mask_secret_values

internal_logger = logging.getLogger("optics.internal")


class EventStatus(str, Enum):
    """Possible statuses for events."""
    NOT_RUN = "NOT_RUN"
    RUNNING = "RUNNING"
    PASS = "PASS" #nosec
    FAIL = "FAIL"
    ERROR = "ERROR"
    SKIPPED = "SKIPPED"
    RETRYING = "RETRYING"


class EntityType(StrEnum):
    """What an event is about: a test case holds modules, a module holds keywords, a popup event names its keyword."""
    EXECUTION = "execution"
    TEST_CASE = "test_case"
    MODULE = "module"
    KEYWORD = "keyword"
    SESSION = "session"
    POPUP = "popup"


class CommandType(str, Enum):
    """Possible command types."""
    RETRY = "Retry"
    ADD = "Add"
    SKIP = "Skip"
    PAUSE = "Pause"
    RESUME = "Resume"


class Event(BaseModel):
    """Structure for an event."""
    entity_type: str = Field(...,
                             description="Type of entity (e.g., test_case, module, keyword)")
    entity_id: str = Field(..., description="Unique ID of the entity")
    name: str = Field(..., description="Human-readable name of the entity")
    status: EventStatus = Field(..., description="Status of the entity")
    message: str = Field(
        default="", description="Additional details about the event")
    code: Optional[str] = Field(default=None, description="Error code of a failure or error, e.g. E0201")
    parent_id: Optional[str] = Field(
        default=None, description="ID of the parent entity (e.g., module for keyword, test_case for module)")
    extra: Dict[str, str] = Field(
        default_factory=dict, description="Additional metadata (e.g., session_id for test_case)")
    timestamp: float = Field(default_factory=time.time, description="Event creation time in seconds")
    # NEW FIELDS
    args: Optional[List[Any] | Dict[str, Any]] = Field(default=None, description="Arguments passed to the keyword (if applicable)")
    start_time: Optional[float] = Field(default=None, description="Start time of keyword/module execution (seconds since epoch)")
    end_time: Optional[float] = Field(default=None, description="End time of keyword/module execution (seconds since epoch)")
    elapsed: Optional[float] = Field(default=None, description="Elapsed time for execution (seconds)")
    logs: Optional[List[str]] = None


def redact_event(event: Event) -> Event:
    """``event`` with the current context's secrets masked; the event task and subscribers run without them."""
    return event.model_copy(update={field: mask_secret_values(getattr(event, field)) for field in ("message", "extra", "args", "logs")})


class Command(BaseModel):
    """Structure for a command."""
    command: CommandType = Field(..., description="Type of command")
    entity_id: str = Field(..., description="ID of the entity to act on")
    params: List[str] = Field(
        default_factory=list, description="Optional parameters for the command")
    parent_id: Optional[str] = Field(
        default=None, description="ID of the parent entity, if applicable")


class EventSubscriber(ABC):
    """Abstract base class for event subscribers."""
    @abstractmethod
    async def on_event(self, event: Event) -> None:
        pass


class EventManager:
    """Centralized manager for events and commands."""
    def __init__(self):
        self.event_queue: asyncio.Queue[Event] = asyncio.Queue()
        self.command_queue: asyncio.Queue[Command] = asyncio.Queue()
        self.subscribers: Dict[str, EventSubscriber] = {}
        self._running = False
        self._process_task = None
        internal_logger.debug(f"EventManager initialized: {id(self)}")

    def start(self):
        """Start the event processing loop on the running event loop."""
        if not self._running:
            self._running = True
            self._rehome_queue()
            self._process_task = asyncio.create_task(self._process_events())
            internal_logger.debug(
                f"EventManager started, process_task: {self._process_task}")

    def _rehome_queue(self) -> None:
        """Give the waiting events a queue of the running loop, since a queue bound to an earlier loop refuses every get."""
        waiting: list[Event] = []
        while not self.event_queue.empty():
            waiting.append(self.event_queue.get_nowait())
        self.event_queue = asyncio.Queue()
        for event in waiting:
            self.event_queue.put_nowait(event)

    def stop(self):
        """Stop the event processing loop."""
        self._running = False
        if self._process_task:
            self._process_task.cancel()
            self._process_task = None
        internal_logger.debug("EventManager stopped")

    async def _process_events(self):
        """Background task to process events and notify subscribers."""
        internal_logger.debug("Starting event processing loop")
        queue = self.event_queue
        while self._running:
            try:
                event = await queue.get()
            except asyncio.CancelledError:
                internal_logger.debug("Event processing loop cancelled")
                raise
            except Exception as e:
                # the queue itself failed, so every retry would fail at once and never yield to the loop
                internal_logger.exception(f"Event processing stopped, the event queue failed: {e}")
                self._running = False
                return
            try:
                internal_logger.debug(
                    f"Processing event: {event.model_dump()}")
                for subscriber_id, subscriber in self.subscribers.items():
                    internal_logger.debug(
                        f"Dispatching to subscriber {subscriber_id}: {subscriber}")
                    try:
                        await subscriber.on_event(event)
                    except Exception as e:
                        internal_logger.exception(
                            f"Error in subscriber {subscriber_id}: {e}")
            except asyncio.CancelledError:
                internal_logger.debug("Event processing loop cancelled")
                raise
            except Exception as e:
                internal_logger.exception(f"Error processing event: {e}")
            finally:
                queue.task_done()
        internal_logger.debug("Event processing loop stopped")

    async def publish_event(self, event: Event):
        """Publish an event to the queue."""
        event = redact_event(event)
        internal_logger.debug(f"Publishing event: {event.model_dump()}")
        await self.event_queue.put(event)
        # The put never suspends, and a runner calls its keywords inside the loop: the subscribers get the event now.
        await asyncio.sleep(0)

    async def publish_command(self, command: CommandType, entity_id: str, params: Optional[List[str]] = None, parent_id: Optional[str] = None):
        """Publish a command to the queue."""
        if params is None:
            params = []
        cmd = Command(command=command, entity_id=entity_id,
                      params=params, parent_id=parent_id)
        internal_logger.debug(f"Publishing command: {cmd.model_dump()}")
        await self.command_queue.put(cmd)

    def subscribe(self, subscriber_id: str, subscriber: EventSubscriber):
        """Register a subscriber to receive events."""
        self.subscribers[subscriber_id] = subscriber
        internal_logger.debug(f"Subscribed {subscriber_id}: {subscriber}")

    def unsubscribe(self, subscriber_id: str):
        """Remove a subscriber."""
        self.subscribers.pop(subscriber_id, None)
        internal_logger.debug(f"Unsubscribed {subscriber_id}")

    async def get_command(self) -> Optional[Command]:
        """Retrieve the next command from the queue, if available."""
        if not self.command_queue.empty():
            return await self.command_queue.get()
        return None

    def dump_state(self):
        """Log the current state of the EventManager."""
        internal_logger.debug(
            f"EventManager state: running={self._running}, subscribers={self.subscribers}, event_queue_size={self.event_queue.qsize()}")

    def shutdown(self):
        """Shutdown EventManager and cleanup subscribers."""
        internal_logger.debug("Shutting down EventManager...")

        for subscriber_id, subscriber in self.subscribers.items():
            if hasattr(subscriber, 'close'):
                internal_logger.debug(f"Closing subscriber {subscriber_id}")
                try:
                    subscriber.close()
                except Exception as e:
                    internal_logger.exception(f"Error while closing subscriber {subscriber_id}: {e}")

        self.dump_state()
        self.stop()


class EventManagerRegistry:
    """Registry for managing session-scoped EventManager instances."""

    def __init__(self):
        self._managers: Dict[str, EventManager] = {}
        self._lock = threading.Lock()

    def get_event_manager(self, session_id: str) -> EventManager:
        """Get or create an EventManager for the given session."""
        with self._lock:
            if session_id not in self._managers:
                manager = EventManager()
                internal_logger.debug(f"Created new EventManager for session {session_id}: {id(manager)}")
                self._managers[session_id] = manager
            return self._managers[session_id]

    def remove_session(self, session_id: str) -> None:
        """Remove and cleanup the EventManager for the given session."""
        with self._lock:
            if session_id in self._managers:
                manager = self._managers[session_id]
                manager.stop()
                internal_logger.debug(f"Removed EventManager for session {session_id}: {id(manager)}")
                del self._managers[session_id]

    def get_active_sessions(self) -> list[str]:
        """Get list of active session IDs."""
        with self._lock:
            return list(self._managers.keys())

_event_manager_registry = EventManagerRegistry()

def get_event_manager(session_id: str) -> EventManager:
    """Get the EventManager for a specific session."""
    return _event_manager_registry.get_event_manager(session_id)

def get_event_manager_registry() -> EventManagerRegistry:
    """Get the global EventManagerRegistry instance."""
    return _event_manager_registry

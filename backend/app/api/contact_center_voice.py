import json
import os
from secrets import compare_digest
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, StringConstraints

from app.api.contact_center import ContactCenterRoute
from app.auth import demo_enabled
from app.core import call_ingest, voice_identity
from app.core.contact_center import service
from app.core.contact_center.schemas import Assignment, Code, QueueEntry, QueueRequest, VoiceCommand
from app.core.schemas import Call, CallMessage, CallOutcome, Handoff, Ticket, VerifiedFact
from app.core.voice_grants import AccountField
from app.security import WindowLimit
from app.database import SessionLocal


voice_bearer = HTTPBearer(scheme_name="VoiceBearer", auto_error=False)
VoiceCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(voice_bearer)]


def authorize_voice(credentials: VoiceCredentials) -> None:
    token = os.getenv("IRIS_VOICE_TOKEN")
    if (not service.enabled() or not token or not token.isascii() or any(ch.isspace() for ch in token)
            or not (1 if demo_enabled() else 32) <= len(token) <= 4096):
        raise HTTPException(status_code=503, detail="Интеграция Voice не настроена")
    try:
        operator_tokens = json.loads(os.getenv("IRIS_OPERATOR_TOKENS", "{}"))
    except ValueError:
        operator_tokens = None
    if not isinstance(operator_tokens, dict) or token in operator_tokens:
        raise HTTPException(status_code=503, detail="Интеграция Voice не настроена")
    if credentials is None or len(credentials.credentials) > 4096 or not compare_digest(
        credentials.credentials.encode(), token.encode(),
    ):
        raise HTTPException(
            status_code=401, detail="Нужен сервисный токен Voice", headers={"WWW-Authenticate": "Bearer"},
        )


router = APIRouter(
    prefix="/api/v1/voice", tags=["Voice"], route_class=ContactCenterRoute, dependencies=[Depends(authorize_voice)],
    responses={
        401: {"description": "Нужен сервисный токен Voice"},
        403: {"description": "Требуется контекст текущего звонка"},
        404: {"description": "Звонок или связанная запись не найдены"},
        409: {"description": "Событие несовместимо с текущим состоянием"},
        503: {"description": "Интеграция Voice не настроена"},
    },
)


class VoiceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartCall(VoiceInput):
    provider_call_id: call_ingest.Identifier
    caller_phone: Annotated[str, StringConstraints(max_length=64)] | None = None


class RegisteredCall(Call):
    context_token: str


class ConnectedCall(Call):
    customer_lookup: voice_identity.CustomerMatch | None


class VoiceAccessDenied(BaseModel):
    detail: str
    next_action: Literal["handoff_to_specialist"] | None = None


def public_call(call: Call) -> Call:
    return call.model_copy(update={"customer_id": None, "customer_name": None, "account_number": None})


def require_call_context(
    call_id: call_ingest.Identifier,
    x_iris_call_context: Annotated[str | None, Header(description="Токен контекста из регистрации звонка. Обязателен.")] = None,
) -> str:
    token = os.getenv("IRIS_VOICE_TOKEN", "")
    if not voice_identity.matches_call_context(call_id, x_iris_call_context, token):
        raise HTTPException(403, "Требуется контекст текущего звонка")
    return call_id


CallContext = Annotated[str, Depends(require_call_context)]
lookup_limit = WindowLimit(12, 300, max_keys=4096)


HandoffText = Annotated[str, StringConstraints(max_length=4000)]


class VoiceFact(VerifiedFact):
    model_config = ConfigDict(extra="forbid")

    text: HandoffText
    source: Annotated[str, StringConstraints(max_length=128)]
    checked_at: AwareDatetime


class VoiceHandoff(Handoff):
    model_config = ConfigDict(extra="forbid")

    ticket_id: call_ingest.Identifier
    customer_request: HandoffText
    summary: HandoffText
    customer_report: HandoffText
    verified_facts: list[VoiceFact] = Field(max_length=32)
    assumptions: list[HandoffText] = Field(default_factory=list, max_length=32)
    actions_taken: list[HandoffText] = Field(default_factory=list, max_length=32)
    open_question: HandoffText
    secondary_questions: list[HandoffText] = Field(max_length=32)
    confirmed_at: AwareDatetime


class ConfirmTicket(VoiceInput):
    handoff: VoiceHandoff
    confirmation_message_id: PositiveInt
    department: Code
    account_number: call_ingest.Identifier | None = None


class FinishCall(VoiceInput):
    status: call_ingest.FinalStatus
    outcome: CallOutcome


class LiveAsteriskCalls(BaseModel):
    call_ids: list[str]


AsteriskCallId = Annotated[str, StringConstraints(pattern=r"^call_[0-9a-f]{64}$")]


class ReconcileAsteriskCalls(VoiceInput):
    call_ids: Annotated[list[AsteriskCallId], Field(max_length=100)]


class ReconciledAsteriskCalls(BaseModel):
    finished_call_ids: list[str]


@router.get("/live-asterisk-calls")
def list_live_asterisk_calls() -> LiveAsteriskCalls:
    return LiveAsteriskCalls(call_ids=call_ingest.live_asterisk_call_ids())


@router.post("/reconcile-calls")
def reconcile_asterisk_calls(data: ReconcileAsteriskCalls) -> ReconciledAsteriskCalls:
    return ReconciledAsteriskCalls(finished_call_ids=call_ingest.finish_missing_asterisk_calls(data.call_ids))


@router.post("/calls")
def start_call(data: StartCall) -> RegisteredCall:
    call = public_call(call_ingest.start_call(data.provider_call_id, data.caller_phone))
    return RegisteredCall(**call.model_dump(), context_token=voice_identity.call_context_token(
        call.id, os.environ["IRIS_VOICE_TOKEN"],
    ))


@router.post("/calls/{call_id}/connected")
def mark_connected(call_id: CallContext) -> ConnectedCall:
    call, lookup = voice_identity.connect_and_search(call_id)
    return ConnectedCall(**public_call(call).model_dump(), customer_lookup=lookup)


@router.post("/calls/{call_id}/customer-search", responses={429: {"description": "Лимит поиска исчерпан"}})
def search_customer(call_id: CallContext, data: voice_identity.CustomerSearch) -> voice_identity.CustomerMatch:
    if not lookup_limit.take(call_id):
        raise HTTPException(429, "Лимит поиска клиента исчерпан", headers={"Retry-After": "300"})
    return voice_identity.search(call_id, data)


@router.get("/calls/{call_id}/account", response_model=voice_identity.VoiceAccount, response_model_exclude_none=True, responses={
    403: {"description": "Требуется контекст текущего звонка или перевод к специалисту", "model": VoiceAccessDenied},
})
def get_account_details(
    call_id: CallContext,
    field: Annotated[AccountField | None, Query()] = None,
    x_iris_provider_grant: Annotated[str | None, Header(description="Подписанное разрешение провайдера для чтения CRM")] = None,
):
    try:
        return voice_identity.account_for_voice(call_id, field, x_iris_provider_grant)
    except voice_identity.SpecialistRequired:
        return JSONResponse(VoiceAccessDenied(
            detail="Для доступа к данным счёта нужен специалист", next_action="handoff_to_specialist",
        ).model_dump(), status_code=403)


@router.post("/calls/{call_id}/messages")
def append_message(call_id: CallContext, message: call_ingest.MessageInput) -> CallMessage:
    return call_ingest.append_message(call_id, message)


@router.post("/calls/{call_id}/summary")
def update_summary(call_id: CallContext, change: call_ingest.SummaryInput) -> Call:
    return public_call(call_ingest.update_summary(call_id, change))


@router.post("/calls/{call_id}/ticket")
def confirm_ticket(call_id: CallContext, data: ConfirmTicket) -> Ticket:
    ticket = call_ingest.confirm_ticket(
        call_id, data.handoff, data.confirmation_message_id, data.department, data.account_number,
    )
    return ticket.model_copy(update={"customer_id": None, "customer_name": None, "account_number": None})


@router.post("/calls/{call_id}/handoff")
def request_operator(call_id: CallContext, data: QueueRequest) -> QueueEntry:
    with service.transaction() as db:
        return service.request_operator(db, call_id, data)


@router.get("/calls/{call_id}/assignment")
def get_assignment(call_id: CallContext) -> Assignment | None:
    with SessionLocal() as db:
        return service.assignment_for_call(db, call_id)


@router.post("/calls/{call_id}/assignments/{assignment_id}/connected")
def confirm_connection(call_id: CallContext, assignment_id: call_ingest.Identifier) -> Assignment:
    with service.transaction() as db:
        return service.confirm_connection(db, call_id, assignment_id)


@router.post("/calls/{call_id}/assignments/{assignment_id}/failed")
def fail_connection(call_id: CallContext, assignment_id: call_ingest.Identifier) -> Assignment:
    with service.transaction() as db:
        return service.fail_connection(db, call_id, assignment_id)


@router.get("/calls/{call_id}/commands")
def list_commands(call_id: CallContext) -> list[VoiceCommand]:
    with SessionLocal() as db:
        return service.list_commands(db, call_id)


@router.post("/calls/{call_id}/commands/{command_id}/ack")
def acknowledge_command(call_id: CallContext, command_id: call_ingest.Identifier) -> VoiceCommand:
    with service.transaction() as db:
        return service.acknowledge_command(db, call_id, command_id)


@router.post("/calls/{call_id}/finish")
def finish_call(call_id: CallContext, data: FinishCall) -> Call:
    return public_call(call_ingest.finish_call(call_id, data.status, data.outcome))

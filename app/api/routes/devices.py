from typing import Annotated

from fastapi import APIRouter, Query, Response, status
from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert

from app.api.deps import CurrentUser, SessionDep
from app.models.device import Device
from app.schemas.device import DeviceIn
from app.schemas.text import Text

router = APIRouter(prefix="/devices", tags=["devices"])


@router.put("", status_code=status.HTTP_204_NO_CONTENT)
async def register_device(body: DeviceIn, user: CurrentUser, session: SessionDep) -> Response:
    """Запоминает устройство для push-уведомлений. Повторный вызов обновляет запись."""
    statement = insert(Device).values(
        user_id=user.id,
        token=body.token,
        platform=body.platform,
        timezone=body.timezone,
        reminder_lead_min=body.reminder_lead_min,
    )
    # Токен принадлежит установке приложения, а не человеку: если на том же телефоне вошёл
    # другой пользователь, устройство переходит к нему, и прежнему уведомления туда не идут.
    statement = statement.on_conflict_do_update(
        index_elements=["token"],
        set_={
            "user_id": statement.excluded.user_id,
            "platform": statement.excluded.platform,
            "timezone": statement.excluded.timezone,
            "reminder_lead_min": statement.excluded.reminder_lead_min,
            "updated_at": func.now(),
        },
    )
    await session.execute(statement)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def unregister_device(
    user: CurrentUser,
    session: SessionDep,
    token: Annotated[Text, Query(min_length=1, max_length=512)],
) -> Response:
    """Отключает уведомления на устройстве: при выходе из аккаунта или по желанию пользователя."""
    await session.execute(delete(Device).where(Device.token == token, Device.user_id == user.id))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

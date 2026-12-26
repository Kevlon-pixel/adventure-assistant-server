from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse

from app.api.deps import OptionalUser, SessionDep, limit_guests
from app.schemas.trip_plan import AreasNotReady, TripPlanOut, TripPlanRequest
from app.services import recommendations

router = APIRouter(tags=["routing"])


@router.post(
    "/recommendations/trip-plan",
    response_model=TripPlanOut,
    responses={status.HTTP_409_CONFLICT: {"model": AreasNotReady}},
    dependencies=[Depends(limit_guests)],
)
async def recommend_trip(
    body: TripPlanRequest, user: OptionalUser, session: SessionDep
) -> TripPlanOut | JSONResponse:
    """План поездки по одному или нескольким городам. Как и план по одной точке, не сохраняется."""
    try:
        return await recommendations.recommend_trip(session, user, body)
    except recommendations.AreasNotReadyError as error:
        # Общий обработчик ошибок отдаёт только текст, а приложению нужно знать, каких областей ждать.
        content = AreasNotReady(detail=str(error), area_ids=error.area_ids)
        return JSONResponse(content.model_dump(mode="json"), status_code=status.HTTP_409_CONFLICT)

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import SQLModel, Session, select

from app.db import get_session
from app.services.configuration import ConfigurationError
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services.catalog_visibility import CatalogVisibilityEvaluator


class LibrarySongsPage(SQLModel):
    songs: list[Song]
    total: int
    limit: int
    offset: int


router = APIRouter(
    prefix="/library",
    tags=["library"],
)


@router.get("/songs", response_model=list[Song] | LibrarySongsPage)
def get_songs(
    limit: int = 100,
    search: str | None = None,
    session: Session = Depends(get_session),
    hide_excluded: bool = False,
    offset: int = 0,
    include_total: bool = False,
):
    """
    Return logical karaoke songs ordered by play count.

    Optionally search by artist or title.
    """

    limit = max(1, min(limit, 500))
    offset = max(0, offset)

    statement = select(Song)

    if search:
        search = search.strip()

        if search:
            pattern = f"%{search}%"

            statement = statement.where(
                (Song.artist.ilike(pattern)) # pylint: disable=no-member
                | (Song.title.ilike(pattern)) # pylint: disable=no-member
            )

    statement = (
        statement
        .order_by(Song.play_count.desc()) # pylint: disable=no-member
    )

    songs = session.exec(statement).all()
    if hide_excluded:
        try:
            evaluator = CatalogVisibilityEvaluator()
            visible_ids = {
                song_id for song_id, filepath in session.exec(
                    select(SongVersion.song_id, SongVersion.filepath)
                ).all() if evaluator.is_version_visible(filepath)
            }
            songs = [song for song in songs if song.id in visible_ids]
        except (OSError, ValueError) as error:
            raise HTTPException(status_code=500, detail=str(error) if isinstance(error, ConfigurationError) else "Catalog visibility could not be evaluated") from error
    page = songs[offset:offset + limit]
    if include_total:
        return LibrarySongsPage(songs=page, total=len(songs), limit=limit, offset=offset)
    return page

@router.get("/songs/{song_id}/versions", response_model=list[SongVersion])
def get_song_versions(
    song_id: int,
    session: Session = Depends(get_session),
):
    song = session.get(Song, song_id)

    if song is None:
        raise HTTPException(
            status_code=404,
            detail="Song not found",
        )

    statement = (
        select(SongVersion)
        .where(SongVersion.song_id == song_id)
        .order_by(SongVersion.play_count.desc())  # pylint: disable=no-member
    )

    return session.exec(statement).all()

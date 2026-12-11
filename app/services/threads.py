from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Thread, User


async def require_user(db: AsyncSession, user_id: UUID) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


async def owned_thread(db: AsyncSession, thread_id: UUID, user_id: UUID) -> Thread:
    thread = await db.get(Thread, thread_id)
    if thread is None or thread.user_id != user_id:
        raise HTTPException(status_code=404, detail="Thread not found")
    return thread


async def create_thread(db: AsyncSession, user_id: UUID, title: str) -> Thread:
    """Flush a new thread; the caller owns the surrounding transaction."""
    await require_user(db, user_id)
    thread = Thread(user_id=user_id, title=title)
    db.add(thread)
    await db.flush()
    return thread

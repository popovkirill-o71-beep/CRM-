import json

from aiogram.fsm.storage.redis import RedisStorage


def draft_cache(state):
    if state is None or not isinstance(getattr(state, "storage", None), RedisStorage):
        return None, None
    key = state.key
    return state.storage.redis, f"crm:meeting-draft:{key.bot_id}:{key.chat_id}:{key.user_id}"


async def load_draft(state):
    redis, key = draft_cache(state)
    if redis is None:
        return None
    stored = await redis.get(key)
    return json.loads(stored) if stored else None


async def remember_draft(state):
    redis, key = draft_cache(state)
    if redis is None:
        return
    data = await state.get_data()
    if (data.get("mode") in {"meeting", "team"} and
            all(data.get(field) for field in ("filename", "day", "stream", "source_key"))):
        await redis.set(key, json.dumps(data, ensure_ascii=False))


async def forget_draft(state, source_key=None):
    redis, key = draft_cache(state)
    if redis is None:
        return
    if source_key is not None:
        saved = await load_draft(state)
        if not saved or saved.get("source_key") != source_key:
            return
    await redis.delete(key)


async def track_meeting_draft(handler, event, data):
    state = data.get("state")
    await remember_draft(state)
    result = await handler(event, data)
    await remember_draft(state)
    return result

from fastapi import APIRouter

from app.api.v1 import (
    characters,
    critic,
    director,
    production_bible,
    projects,
    reviews,
    scenes,
    script_upload,
    scripts,
    sources,
    video_gen_prompt,
    webhooks,
)

api_router = APIRouter()
api_router.include_router(projects.router)
api_router.include_router(script_upload.router)
api_router.include_router(sources.router)
api_router.include_router(scripts.router)
api_router.include_router(characters.router)
api_router.include_router(scenes.router)
api_router.include_router(director.router)
api_router.include_router(production_bible.router)
api_router.include_router(video_gen_prompt.router)
api_router.include_router(reviews.router)
api_router.include_router(critic.router)
api_router.include_router(webhooks.router)

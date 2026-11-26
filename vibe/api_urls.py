from django.urls import path

from . import api, games, quizviews

app_name = "vibe_api"
urlpatterns = [
    path("player/config", api.config, name="config"),
    path("player/heartbeat", api.heartbeat, name="heartbeat"),
    path("player/ack", api.ack, name="ack"),
    path("player/plays", api.plays, name="plays"),
    path("player/agent", api.agent, name="agent"),
    path("player/widgets", api.widgets, name="widgets"),
    path("player/screenshot", api.screenshot, name="screenshot"),
    path("player/proof", api.proof, name="proof"),
    path("player/web/<str:name>", api.web, name="web"),
    path("install.sh", api.install, name="install"),
    path("media/<str:kind>/<int:pk>", api.media, name="media"),
    path("game/<str:token>/", games.game_screen, name="game_screen"),
    path("game/<str:token>/state.json", games.game_state, name="game_state"),
    path("ticket/<str:token>/<int:n>", games.ticket_public, name="ticket"),
    path("quiz/<str:token>/", quizviews.quiz_phone, name="quiz_phone"),
    path("quiz/<str:token>/state.json", quizviews.quiz_phone_state, name="quiz_phone_state"),
    path("quiz/<str:token>/answer", quizviews.quiz_phone_answer, name="quiz_phone_answer"),
    path("quiz/<str:token>/image/<int:pk>", quizviews.quiz_image, name="quiz_image"),
]

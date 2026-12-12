from django.urls import path

from live import views

app_name = "live"

urlpatterns = [
    path("", views.index, name="index"),
    path("start/", views.start, name="start"),
    path("manifest.webmanifest", views.manifest, name="manifest"),
    path("<int:pk>/", views.board, name="board"),
    path("<int:pk>/act/<slug:name>/", views.act, name="act"),
    path("<int:pk>/undo/<int:action_pk>/", views.undo, name="undo"),
    path("<int:pk>/players/", views.seating, name="seating"),
    path("<int:pk>/players/seat/", views.seat, name="seat"),
    path("<int:pk>/players/new/", views.seat_new, name="seat_new"),
    path("<int:pk>/players/<int:player_pk>/late/", views.late_sheet, name="late"),
    path("<int:pk>/begin/", views.begin_sheet, name="begin"),
    path("<int:pk>/unpay/<int:result_pk>/", views.unpay_sheet, name="unpay"),
    path("<int:pk>/player/<int:result_pk>/", views.player_sheet, name="player"),
    path("<int:pk>/bust/<int:result_pk>/", views.bust_sheet, name="bust"),
    path("<int:pk>/exit/<int:result_pk>/", views.exit_sheet, name="exit"),
    path("<int:pk>/exit/<int:result_pk>/preview/", views.exit_preview, name="exit_preview"),
    path("<int:pk>/blinds/", views.blinds, name="blinds"),
    path("<int:pk>/tablo/", views.tablo, name="tablo"),
    path("<int:pk>/tablo/state/", views.tablo_state, name="tablo_state"),
    path("<int:pk>/tablo/act/<slug:name>/", views.tablo_act, name="tablo_act"),
    path("themes/<int:pk>/preview/", views.theme_preview, name="theme_preview"),
    path("themes/<int:pk>/preview/state/", views.theme_preview_state, name="theme_preview_state"),
    path("<int:pk>/results/", views.results, name="results"),
    path("<int:pk>/results/preview/", views.results_preview, name="results_preview"),
    path("<int:pk>/close/", views.close, name="close"),
    path("<int:pk>/cancel/", views.cancel, name="cancel"),
    path("<int:pk>/cash/", views.start_cash, name="start_cash"),
]

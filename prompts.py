"""Interactive CLI prompts that configure a Player."""
import click
import questionary

from database import ACTION_GROUPS, VIDEO_TRANSITIONS
from player import Player
from utility import file_picker


def ask_yes_no(message: str) -> bool:
    return questionary.select(message, choices=["Yes", "No"]).ask() == "Yes"


def action_choices() -> list:
    choices = []
    for group, actions in ACTION_GROUPS.items():
        choices.append(questionary.Choice(f"-----------------{group}-----------------", disabled="-"))
        choices.extend(actions)
    return choices


def ask_end_detection(player: Player) -> None:
    """Fixed offset after each action, or auto detect when another player takes over."""
    answer = questionary.select("Auto clip end detection or fixed end offset?",
                                choices=["Auto detect", "Manual Offset"]).ask()
    player.manual_end = answer == "Manual Offset"
    if player.manual_end:
        player.end_offset = click.prompt("Enter an end offset after each action occurs (s)", type=int)


def ask_audio(player: Player) -> None:
    if ask_yes_no(f"Use custom audio for {player.name}?"):
        path = file_picker("*.mp3 *.wav *.aac *.m4a *.flac *.ogg *.opus *.wma *.aiff *.alac")
        if path:
            player.custom_audio = path


def ask_action_conclusion(player: Player) -> None:
    selected = questionary.select(
        f"Successful/unsuccessful actions only or include both? for {player.name}",
        choices=["Both", "Successful", "Unsuccessful"],
        use_arrow_keys=True,
    ).ask()
    if selected != "Both":
        player.action_conclusion = selected


def ask_event_filter(player: Player) -> None:
    if not ask_yes_no(f"Filter specific actions for {player.name}?"):
        return
    selected = questionary.checkbox(
        message="Select actions to filter",
        choices=action_choices(),
        validate=lambda c: True if len(c) > 0 else "Select atleast one option",
    ).ask()
    if selected:
        player.filtered_events = selected


def ask_transition(player: Player) -> None:
    if ask_yes_no("Use a video transition effect?"):
        player.chosen_transition = questionary.select(
            message="Select video transition to apply per action",
            choices=VIDEO_TRANSITIONS,
        ).ask()


def configure_player(player: Player) -> None:
    ask_end_detection(player)
    ask_audio(player)
    ask_action_conclusion(player)
    ask_event_filter(player)
    ask_transition(player)
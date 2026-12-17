from curl_cffi import requests as curl_requests
from lxml import html
import re
import click
import json
import os
import tempfile
from typing import Any
import cv2
import questionary
from utility import file_picker
import database
from player import Player
from prompts import configure_player
import clipper
import action_analyser
from concurrent.futures import ThreadPoolExecutor, as_completed
import sys

from database import VIDEO_CONFIG

IMPERSONATE_TARGETS = ["chrome131", "chrome133a", "chrome136", "chrome", "safari17_0"]

def validate_whoscored_link(ctx: click.Context, param: click.Parameter, value: str) -> str:
    """
    Validation callback for WhoScored link, if BadParameter is raised, repeats input until correct.
    Args:
        ctx (click.Context): Click context, automatically passed in & not used.
        param (click.Parameter): Click parameter, automatically passed in & not used.
        value (str): URL provided by the user.

    Returns:
        str: The validated URL.

    Raises:
        click.BadParameter: Is raised when regex pattern does not match value.
    """
    pattern = r"^https://www\.whoscored\.com/matches/\d+/live(?:/.*)?$"
    if not re.match(pattern, value):
        raise click.BadParameter(
            "Must be https://www.whoscored.com/matches/<id>/live/..."
        )

    VIDEO_CONFIG["match_id"] = re.search(r"/matches/(\d+)", value).group(1)
    return value

def get_video(type: int) -> bool:
    """
    Opens a file browser window to look for video formats.
    Stores the paths to first_half_path or second_half_path

    Returns:
       boolean: True if path is set or else False

    """
    video = file_picker("*.mp4 *.mkv *.mov *.avi *.webm *.flv *.wmv *.mpeg *.mpg *.m4v *.ts")
    if not video:
        click.secho("Can't find video", fg="red")
        return False

    if type == 1:
        VIDEO_CONFIG["first_half_path"] = video
    elif type == 2:
        VIDEO_CONFIG["second_half_path"] = video
    else:
        click.secho("Invalid input, 1 or 2 should be used", fg="red")
        return False

    return True



def get_start_offset():
    """ Store the offset before action occurs via user input """
    VIDEO_CONFIG["start_offset"] = click.prompt(text=click.style("Seconds before action occurs offset", bold= True, fg="green"), type=click.IntRange(min=0))


def get_watermark_img():
    path = file_picker("*.png *.jpg *.jpeg *.webp")

    if not path:
        click.secho("Can't find watermark path", fg="red")
        return False

    VIDEO_CONFIG["watermark_path"] = path

    return True



@click.command()
@click.option("--link",
              prompt=click.style("Enter WhoScored link (must be a live link!)",
              bold = True,
              fg = "cyan"),
              help= "The WhoScored match link",
              callback = validate_whoscored_link)
def start_program(link: str) -> None :

    """
    The main function that calls on program start.
    Handles user input gathering and calls the pipeline
    to begin timeline gathering and video cropping.

    Args:
        link (str): WhoScored link, must be a live link else repeats.
    """


    # Input both video halves
    click.secho("Select first half video", fg="green", bold = True)
    first_half_valid = get_video(1)
    if not first_half_valid : return

    click.secho("Select second half video", fg="green", bold=True)
    second_half_valid = get_video(2)
    if not second_half_valid: return

    watermark_option = questionary.select(message="Apply global picture watermark?", choices=["Yes", "No"]).ask()

    if watermark_option == "Yes":
        get_watermark_img()




    # Sync video with match time (if required)
    needs_calibration = click.confirm("Do the videos need calibrating? (video time matches match time?)", default=True)
    if needs_calibration:
        calibrate_halves()

    # Applies a negative offset at start time before we ffmpeg crop
    get_start_offset()

    # Get match info via selenium
    click.secho("Loading site...", fg="green", bold = True)
    match_dict, match_info = parse_site(link)
    if match_dict is None:
        return

    # Choose players to create a compilation of
    initialize_player_class(match_dict)

    # Go through players_list and start the compilation creation
    start_pipeline(match_info)




def get_match_time_manual(video_path: str, seek_minute: int) -> None:

    """
    1. Display a frame of a video via video_path
    2. Go to seek_minutes into a video
    3. Wait for player input to close the image
    4. Display input with message to input the match time shown
    5. Go back to 4 if input is wrong format.

    Args:
         video_path (str): Path to input video, should be first half or second half
         seek_minute (int): Minute to go to in the video, should be VIDEO_CONFIG["timer_timestamp_minute"]

    Returns:
        int: minutes
        int: seconds

    """
    vid = cv2.VideoCapture(video_path)
    cv2.namedWindow("Preview", cv2.WINDOW_AUTOSIZE)
    cv2.setWindowProperty("Preview", cv2.WND_PROP_TOPMOST, 1)
    vid.set(cv2.CAP_PROP_POS_MSEC, seek_minute * 60_000)
    success, image = vid.read()
    vid.release()

    if not success:
        click.secho("Failed to read frame", fg="red")
        return

    # Show image
    cv2.imshow("Preview", image)
    click.secho("Look at the match clock, then press any key to close", fg="yellow")
    cv2.waitKey(0)
    cv2.destroyAllWindows()

    # Get manual input after image is closed
    while True:
        time_input = click.prompt("Enter match time shown (MM:SS)", type=str)

        try:
            parts = time_input.split(":")
            minutes = int(parts[0])
            seconds = int(parts[1])

            if 0 <= minutes <= 120 and 0 <= seconds <= 59:
                return minutes, seconds
            else:
                click.secho("Invalid time range", fg="red")
        except (ValueError, IndexError):
            click.secho("Use format MM:SS (e.g. 45:27)", fg="red")


def calibrate_halves() -> None:
    """
    Calculate the time offset to sync match time with the unmatched video input.
    This relies on the user inputting the match time after being shown a frame
    VIDEO_CONFIG["timer_timestamp_minute"] minutes in a video.
    """

    # Calibrate both halves by showing a frame and asking for match time in both halves.
    for i in range(2):
        half = "First Half" if i == 0 else "Second Half"
        path = VIDEO_CONFIG["first_half_path"] if i == 0 else VIDEO_CONFIG["second_half_path"]

        click.secho(f"\n{half}: Look at the match clock in the image", fg="green")

        result = get_match_time_manual(path, VIDEO_CONFIG["timer_timestamp_minute"])

        if result is None:
            continue

        minutes, seconds = result
        detected_seconds = (minutes * 60) + seconds

        if i == 0:
            expected_seconds = VIDEO_CONFIG["timer_timestamp_minute"] * 60
        else:
            expected_seconds = (VIDEO_CONFIG["timer_timestamp_minute"] + 45) * 60

        offset = detected_seconds - expected_seconds

        click.secho(f"Time: {minutes:02d}:{seconds:02d}", fg="cyan")
        click.secho(f"Offset: {offset} seconds", fg="green")

        VIDEO_CONFIG["first_half_offset" if i == 0 else "second_half_offset"] = offset


def fetch_match_page(link: str) -> str | None:
    for target in IMPERSONATE_TARGETS:
        try:
            page = curl_requests.get(link, impersonate=target, timeout=20)
        except Exception as e:
            print(f"{target}: request error ({e})")
            continue

        if page.status_code == 200 and "matchCentreData" in page.text:
            print(f"Fetched OK using {target}")
            return page.text

        print(f"{target}: HTTP {page.status_code}")
    return None

def parse_site(link: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
    """
    Use Beautiful Soup to web scrape WhoScored, which provides player's event data.
    Stores its data in a file to skip this step if program is reran on same match in the future.
    Args:
        link (str): Link to site
    Returns:
        tuple[dict[str, Any], list[dict[str, Any]]]:
            A tuple where:
            - match_dict - matchCentreData dictionary
            - match_event - All player events in the current match

    """
    # check if exists first and use that data instead
    exists = database.init_db()

    if exists:
        match_dict = database.get_db_dict(VIDEO_CONFIG["match_id"], "match_dict")
        match_events = database.get_db_dict(VIDEO_CONFIG["match_id"], "events")
        if not match_dict:
            print("Missing match_dict in db, we'll create it")
        if not match_events:
            print("Missing match_events in db, we'll create it")

        if match_dict and match_events:
            click.secho("Match data already exists in database!, using!", fg="yellow")
            return match_dict, match_events


    # driver = webdriver.Chrome()
    # driver.get(link)

    page = fetch_match_page(link)
    if page is None:
        click.secho("Couldn't fetch the match page from WhoScored", fg="red")
        return None, None

    tree = html.fromstring(page)
    elements = tree.xpath('//script[contains(text(), "matchCentreData")]')

    if not elements:
        click.secho("Can't find matchCentreData from link", fg="red")
        return None, None

    element = elements[0]

    click.secho("Site loaded and looks correct, starting parse...", fg="green", bold=True)
    # raw_decode stops at the end of the object, whatever the line endings are
    raw = element.text.split("matchCentreData:", 1)[1].lstrip()
    match_dict, _ = json.JSONDecoder().raw_decode(raw)
    match_event = match_dict['events']
    match_player_dict = match_dict["playerIdNameDictionary"]

    database.add_to_db(VIDEO_CONFIG["match_id"],
                       json.dumps(match_dict),
                       json.dumps(match_player_dict),
                       json.dumps(match_event))


    return match_dict, match_event


def combine_videos(player: Player, output_file: str) -> None:
    """
    Use Ffmpeg to join the first half and second half compilations.
    Args:
        player (Player): Player class
        output_file (str): Path of the output video
    """
    # Returns early if one file input is missing, this usually means the player
    # only has actions in one half, meaning combination is unnecessary.
    if player.first_half_output is None or player.second_half_output is None:
        print("No point combining this player, one half is missing. Potentially no actions in one half.")
        return

    with tempfile.TemporaryDirectory() as work_dir:
        # The halves can be built differently, so give both the same timescale
        # and audio format first. Video is copied, so this is quick.
        parts = []
        for i, half in enumerate((player.first_half_output, player.second_half_output)):
            part = os.path.join(work_dir, f"half{i}.mp4")
            clipper.run_ffmpeg(["-i", half, "-c:v", "copy", "-video_track_timescale", "90000",
                                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                                part], part)
            parts.append(part)

        list_path = os.path.join(work_dir, "halves.txt")
        clipper.write_concat_list(list_path, parts)

        args = ["-f", "concat", "-safe", "0", "-i", list_path]
        if player.custom_audio is not None:
            args += ["-stream_loop", "-1", "-i", player.custom_audio,
                     "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                     "-map", "0:v", "-map", "1:a", "-shortest"]
        else:
            args += ["-c", "copy"]

        clipper.run_ffmpeg([*args, output_file], output_file)

    print(f"Combined to: {output_file}")

def get_events(match_event: list[dict[str, Any]], players_list: dict[str, Player]):
    """Build individual action clips using WhoScored event timestamps.

    Passes are extended to the next identifiable on-ball event so the clip
    includes the ball reaching a teammate or being intercepted. Other actions
    use their own event timestamp plus a small amount of post-action footage.
    """
    # Rebuild from scratch so rerunning the pipeline cannot duplicate clips.
    for player in players_list.values():
        player.first_half_events.clear()
        player.second_half_events.clear()
        player.current_start = None
        player.current_end = None
        player.current_period = None
        player.start_event_type = None
        player.success = None

    analysed = action_analyser.analyse_player_actions(match_event, players_list, VIDEO_CONFIG)

    for player_id, events in analysed.items():
        player = players_list.get(str(player_id))
        if player is None:
            continue

        for event_data in events:
            period = event_data["period"]
            offset_key = "first_half_offset" if period == "FirstHalf" else "second_half_offset"
            calibration_offset = float(VIDEO_CONFIG.get(offset_key, 0) or 0)

            # Convert match-relative event times into the corresponding video time.
            # clipper.py applies the user's pre-action offset exactly once.
            adjusted = {
                **event_data,
                "start": float(event_data["start"]) - calibration_offset,
                "end": float(event_data["end"]) - calibration_offset,
            }

            if period == "FirstHalf":
                player.first_half_events.append(adjusted)
            elif period == "SecondHalf":
                player.second_half_events.append(adjusted)



def start_clipping(player: Player, player_events: list[dict[str, Any]]) -> None:
    """
    Create one half's compilation for a player

    Args:
        player (player): The player class (should have processed data already)
        player_events (list[dict[str, Any]]): The first/second half events of a specific player (inside player class)
    """
    period = player_events[0]['period']

    os.makedirs(player.name, exist_ok=True)
    output_file = os.path.join(player.name, f"{VIDEO_CONFIG['match_id']}_{player.name}_{period}_comp.mp4")
    video_path = VIDEO_CONFIG["first_half_path"] if period == "FirstHalf" else VIDEO_CONFIG["second_half_path"]

    print(f"Started clipping: {output_file}")
    if not clipper.render(player_events, video_path, output_file, player.chosen_transition, player.custom_audio):
        print(f"{player.name}: no clips inside the video for {period}")
        return

    attribute = "first_half_output" if period == "FirstHalf" else "second_half_output"
    setattr(player, attribute, output_file)
    print(f"Saved to: {output_file}")


def initialize_player_class(match_dict: dict[str, str]):
    """
    Begins the process to initiate a custom player class and store into the
    VIDEO_CONFIG["players_list"][id] dictionary

    Args:
        match_dict (dict[str, str]): WhoScored matchcentredata dictionary element
    """

    # Get the player's name associated to ID dictionary
    player_dict = match_dict["playerIdNameDictionary"]

    # Convert to an array
    player_array =  [{"name": name, "value": key} for key, name in player_dict.items()]

    # Ask the user to choose the players to create a compilation of
    selected = questionary.checkbox(
        message="Select the player's you want to make a compilation of (press enter when done):",
        choices= player_array,
        validate=lambda choice: True if len(choice) > 0 else "Select at least one option",
    ).ask()

    # Initialize player class for each selected player and store to VIDEO_CONFIG["players_list"]
    for id in selected:
        name = player_dict[id]
        print(f'Initializing player {name} with id {id}')
        new_player = Player(name, id)

        configure_player(new_player)

        # Store player to a dictionary
        VIDEO_CONFIG["players_list"][id] = new_player



def process_player(player: Player) -> None:
    """
    Begins the process to clip processed timeline data of a specific player class

    Args:
        player (player): The custom player class that holds the timeline data of their events
    """

    # Halves run in turn; their cuts are spread across cores by clipper.CUT_POOL
    for events in (player.first_half_events, player.second_half_events):
        if events:
            start_clipping(player, events)

    # Combine the clips into full video
    output_path = os.path.join(
        player.name,
        f"{VIDEO_CONFIG['match_id']}_{player.name}_full_comp.mp4"
    )
    combine_videos(player, output_path)


def start_pipeline(match_info: list[dict[str, Any]]) -> None:
    """
    Begins the process to parse timeline data and concatenate clips together
    Use threads to speed up the process

    Args:
        match_info (list[dict[str,Any]]): The list of events that occurs during the match
    """
    players_list = VIDEO_CONFIG["players_list"]
    get_events(match_info, players_list)

    num_threads = min(os.cpu_count() or 4, len(players_list))
    failed = []
    with ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = {executor.submit(process_player, p): p for p in players_list.values()}
        for future in as_completed(futures):
            name = futures[future].name
            try:
                future.result()
            except Exception as e:
                failed.append(name)
                click.secho(f"\n{name} failed: {type(e).__name__}: {e}", fg="red")

    if failed:
        click.secho(f"Failed players: {', '.join(failed)}", fg="red", bold=True)
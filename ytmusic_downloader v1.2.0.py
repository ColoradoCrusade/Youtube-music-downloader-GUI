import json
import os
import re
import time
import threading
import subprocess
import platform
import unicodedata
import urllib.parse
import urllib.request
import tkinter as tk
from tkinter import messagebox, scrolledtext
from ytmusicapi import YTMusic

try:
    from mutagen.id3 import ID3, TCON, ID3NoHeaderError
    from mutagen._constants import GENRES as ID3V1_GENRES
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False
    ID3V1_GENRES = []

# --- Album genre lookup settings ---
# YouTube Music itself does not expose album genres, so genres are looked up
# from the iTunes Search API (free, no API key required) and cached locally.
GENRE_CACHE_FILENAME = "genre_cache.json"
ITUNES_SEARCH_TIMEOUT = 15
GENRE_LOOKUP_DELAY = 0.5  # seconds between iTunes API lookups (be polite to the server)


# 🔹 Clean up names for safe folder/file creation
def sanitize_name(name: str) -> str:
    """Make safe folder/filename by replacing illegal characters with underscores."""
    return re.sub(r'[<>:"/\\|?*]', '_', name)


def normalize_for_match(text: str) -> str:
    """Lowercase, strip accents and punctuation - for fuzzy album/artist comparison."""
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _genre_cache_path() -> str:
    """Path of the genre cache: next to the script, or the user's home if read-only."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if os.access(script_dir, os.W_OK):
        return os.path.join(script_dir, GENRE_CACHE_FILENAME)
    return os.path.join(os.path.expanduser("~"), "." + GENRE_CACHE_FILENAME)


def load_genre_cache() -> dict:
    """Load cached album genres so repeat runs don't re-query iTunes."""
    try:
        with open(_genre_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_genre_cache(cache: dict):
    """Persist the genre cache (best-effort; never fails a download)."""
    try:
        with open(_genre_cache_path(), "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def fetch_itunes_genre(artist: str, album: str):
    """
    Look up an album's genre via the iTunes Search API (free, no API key).

    Returns the genre string (e.g. "Hip-Hop/Rap"), or None when no confident
    album match is found.
    """
    term = f"{artist} {album}".strip()
    if not term:
        return None
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode({
        "term": term,
        "entity": "album",
        "limit": 10,
    })
    req = urllib.request.Request(url, headers={"User-Agent": "YTMusicDownloader/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=ITUNES_SEARCH_TIMEOUT) as resp:
            results = json.load(resp).get("results", [])
    except Exception:
        return None

    target_artist = normalize_for_match(artist)
    target_album = normalize_for_match(album)
    best, best_score = None, 0
    for res in results:
        r_artist = normalize_for_match(res.get("artistName", ""))
        r_album = normalize_for_match(res.get("collectionName", ""))
        if not r_album or not target_album:
            continue
        album_exact = r_album == target_album
        album_partial = target_album in r_album or r_album in target_album
        artist_exact = r_artist == target_artist
        artist_partial = bool(target_artist) and (target_artist in r_artist or r_artist in target_artist)
        if album_exact and (artist_exact or artist_partial):
            score = 4
        elif album_partial and artist_exact:
            score = 3
        elif not target_artist and album_partial:
            score = 2  # no artist info on our side; accept a partial album match
        else:
            continue
        if score > best_score:
            best, best_score = res, score
    if best and best.get("primaryGenreName"):
        return best["primaryGenreName"]
    return None


class YTMusicDownloaderApp:
    def __init__(self, root):
        self.root = root
        self.root.title("YT Music Downloader")
        self.root.geometry("680x480")
        self.root.minsize(500, 400)

        # --- Top Frame: Input & Buttons ---
        input_frame = tk.Frame(root, padx=10, pady=10)
        input_frame.pack(fill=tk.X)

        tk.Label(input_frame, text="YouTube Music Playlist URL:", font=("Arial", 12)).pack(anchor="w", pady=(0, 5))

        self.url_entry = tk.Entry(input_frame, font=("Arial", 12))
        self.url_entry.pack(fill=tk.X, side=tk.LEFT, expand=True, padx=(0, 10))

        # Open Folder Button (Matches Start button style: Green bg, Black text)
        self.folder_btn = tk.Button(
            input_frame,
            text="Open Folder",
            bg="#4CAF50",
            fg="black",
            font=("Arial", 11, "bold"),
            command=self.open_download_folder
        )
        self.folder_btn.pack(side=tk.RIGHT, padx=(0, 5))

        # Start button with black text on green background
        self.start_btn = tk.Button(
            input_frame,
            text="Start Download",
            bg="#4CAF50",
            fg="black",
            font=("Arial", 11, "bold"),
            command=self.start_download_thread
        )
        self.start_btn.pack(side=tk.RIGHT)

        # Checkbox: also re-tag already-downloaded files with genre (no re-download)
        self.retag_existing_var = tk.BooleanVar(value=False)
        self.retag_check = tk.Checkbutton(
            input_frame,
            text="Re-tag existing files with genre (no re-download)",
            variable=self.retag_existing_var,
            font=("Arial", 10),
        )
        self.retag_check.pack(anchor="w", pady=(6, 0))

        # --- Bottom Frame: Console / Progress Log ---
        log_frame = tk.Frame(root, padx=10, pady=10)
        log_frame.pack(fill=tk.BOTH, expand=True)

        tk.Label(log_frame, text="Download Progress:", font=("Arial", 10, "bold")).pack(anchor="w", pady=(0, 5))

        self.log_area = scrolledtext.ScrolledText(log_frame, wrap=tk.WORD, bg="#1e1e1e", fg="#00ff00", font=("Menlo", 11))
        self.log_area.pack(fill=tk.BOTH, expand=True)
        self.log_area.insert(tk.END, "Ready. Paste a YouTube Music playlist URL above and click Start.\n")

    def log(self, message):
        """Helper to safely write text to the GUI log window."""
        self.log_area.insert(tk.END, message + "\n")
        self.log_area.see(tk.END)

    def open_download_folder(self):
        """Opens the DownloadedMusic folder using the OS's native file explorer with an inversion click effect."""
        self.folder_btn.config(bg="black", fg="#4CAF50")
        self.root.after(150, lambda: self.folder_btn.config(bg="#4CAF50", fg="black"))

        base_dir = os.path.abspath("DownloadedMusic")
        os.makedirs(base_dir, exist_ok=True)

        system = platform.system()
        try:
            if system == "Darwin":       # macOS
                subprocess.run(["open", base_dir])
            elif system == "Windows":    # Windows
                os.startfile(base_dir)
            elif system == "Linux":      # Linux
                subprocess.run(["xdg-open", base_dir])
            else:
                self.log(f"❌ Unsupported operating system: {system}")
        except Exception as e:
            self.log(f"❌ Could not open folder: {str(e)}")

    def start_download_thread(self):
        playlist_url = self.url_entry.get().strip()
        if not playlist_url or "playlist?list=" not in playlist_url:
            messagebox.showerror("Error", "Please enter a valid YouTube Music playlist URL.")
            return

        # Disable button during download and invert colors (Black background, Green text)
        self.start_btn.config(state=tk.DISABLED, bg="black", fg="#4CAF50")

        # Run download in a background thread so the GUI window doesn't freeze/lock up
        threading.Thread(target=self.download_playlist, args=(playlist_url,), daemon=True).start()

    # 🔹 Resolve album genres for every track in a playlist
    def resolve_album_genres(self, tracks):
        """
        Find the album genre for each track. YouTube Music doesn't expose genres,
        so each unique album is looked up via the iTunes Search API and cached in
        genre_cache.json (next to the script) to avoid repeat lookups.

        Returns a dict mapping normalized track title -> genre.
        """
        cache = load_genre_cache()
        genre_by_title = {}

        # Map every track to its album (collect unique albums by artist + album name)
        track_album_keys = []
        albums = {}
        for track in tracks:
            album = (track.get('album') or {})
            album_name = album.get('name')
            artists = track.get('artists') or []
            artist_name = artists[0].get('name', '') if artists else ''
            if not album_name:
                track_album_keys.append(None)
                continue
            key = normalize_for_match(f"{artist_name}|{album_name}")
            if key not in albums:
                albums[key] = (artist_name, album_name)
            track_album_keys.append(key)

        if not albums:
            self.log("ℹ️ No album information in playlist - genres will be skipped.")
            return genre_by_title

        self.log(f"🔎 Looking up genres for {len(albums)} unique album(s)...")
        new_lookups = 0
        genre_by_album = {}
        for key, (artist_name, album_name) in albums.items():
            if key in cache:
                genre = cache[key]
                cached = True
            else:
                self.log(f"    Searching iTunes for: {album_name} — {artist_name or 'Unknown artist'}")
                genre = fetch_itunes_genre(artist_name, album_name)
                if genre:
                    cache[key] = genre
                    new_lookups += 1
                time.sleep(GENRE_LOOKUP_DELAY)
                cached = False
            genre_by_album[key] = genre
            if genre:
                self.log(f"    ✓ {album_name}: {genre}" + (" (cached)" if cached else ""))
            else:
                self.log(f"    ✗ No genre found for: {album_name}")

        if new_lookups:
            save_genre_cache(cache)

        # Build the title -> genre map used during downloads / re-tagging
        for track, key in zip(tracks, track_album_keys):
            genre = genre_by_album.get(key) if key else None
            if genre:
                title = track.get('title', '')
                title_norm = normalize_for_match(title)
                if title_norm:
                    genre_by_title[title_norm] = genre
                # Also key by the title with parentheticals stripped: yt-dlp names
                # files after the video title, which often lacks the "(feat. ...)"
                # part of the playlist entry title
                stripped = re.sub(r'\([^)]*\)|\[[^\]]*\]', '', title).strip()
                stripped_norm = normalize_for_match(stripped)
                if stripped_norm and stripped_norm not in genre_by_title:
                    genre_by_title[stripped_norm] = genre

        return genre_by_title

    # 🔹 Write the album genre into a file's ID3 tags
    def tag_genre(self, file_path: str, genre: str) -> bool:
        """Write genre into the file's ID3v2 TCON tag (what iTunes reads), plus the legacy ID3v1 genre byte."""
        if not HAS_MUTAGEN:
            return False
        try:
            tags = ID3(file_path)
        except ID3NoHeaderError:
            tags = ID3()
        except Exception:
            return False
        try:
            tags['TCON'] = TCON(encoding=3, text=genre)
            tags.save(file_path)
        except Exception:
            return False
        self._patch_v1_genre(file_path, genre)
        return True

    @staticmethod
    def _patch_v1_genre(file_path: str, genre: str):
        """
        mutagen leaves the ID3v1 genre byte unset; map the genre onto the legacy
        ID3v1 genre index (or 255 = unknown) so older players and Windows
        Explorer show something sensible too.
        """
        if not ID3V1_GENRES:
            return
        try:
            lowered = genre.strip().lower()
            idx = 255
            for i, name in enumerate(ID3V1_GENRES[:255]):
                if name.lower() == lowered:
                    idx = i
                    break
            with open(file_path, "rb+") as f:
                f.seek(-128, os.SEEK_END)
                if f.read(3) != b"TAG":
                    return
                f.seek(-128 + 97, os.SEEK_END)
                f.write(bytes([idx]))
        except OSError:
            pass

    # 🔹 Re-tag already-downloaded files with their album genre (no re-download)
    def retag_existing_mp3s(self, playlist_folder: str, genre_by_title: dict) -> int:
        """Tag existing .mp3 files in the playlist folder with their album genre.

        Uses the album/artist info yt-dlp embedded in each file (looked up via
        the genre cache / iTunes), falling back to playlist-title matching.
        """
        retagged = 0
        try:
            filenames = sorted(os.listdir(playlist_folder))
        except OSError as e:
            self.log(f"⚠️ Could not read playlist folder: {e}")
            return 0
        cache = load_genre_cache()
        cache_dirty = False
        for fname in filenames:
            if not fname.lower().endswith(".mp3"):
                continue
            path = os.path.join(playlist_folder, fname)
            stem = os.path.splitext(fname)[0]
            genre = None

            # 1) Album/artist info embedded in the file itself
            album_name = artist_name = None
            try:
                tags = ID3(path)
                talb, tpe1 = tags.get('TALB'), tags.get('TPE1')
                if talb is not None and talb.text:
                    album_name = talb.text[0]
                if tpe1 is not None and tpe1.text:
                    artist_name = tpe1.text[0]
            except Exception:
                pass
            if album_name:
                key = normalize_for_match(f"{artist_name or ''}|{album_name}")
                if key in cache:
                    genre = cache[key]
                else:
                    self.log(f"    Searching iTunes for: {album_name} — {artist_name or 'Unknown artist'}")
                    genre = fetch_itunes_genre(artist_name or '', album_name)
                    if genre:
                        cache[key] = genre
                        cache_dirty = True
                    time.sleep(GENRE_LOOKUP_DELAY)

            # 2) Fallback: match the playlist by (paren-stripped) filename
            if not genre:
                genre = genre_by_title.get(normalize_for_match(stem))
                if not genre:
                    stripped = re.sub(r'\([^)]*\)|\[[^\]]*\]', '', stem).strip()
                    genre = genre_by_title.get(normalize_for_match(stripped))

            if genre and self.tag_genre(path, genre):
                retagged += 1
                self.log(f"  🏷️ Re-tagged existing file: {stem} → {genre}")
        if cache_dirty:
            save_genre_cache(cache)
        if retagged:
            self.log(f"  Re-tagged {retagged} existing file(s) with genre.")
        return retagged

    # 🔹 Main function to download songs from a YouTube Music playlist
    def download_playlist(self, playlist_url: str, base_dir="DownloadedMusic"):
        """Download all songs from a YouTube Music playlist with proper titles, metadata, album genres, and high-res album art."""
        try:
            self.log(f"\n=== Downloading playlist: {playlist_url} ===")

            # Initialize YTMusic API (works without authentication for public playlists)
            ytmusic = YTMusic()

            # Extract playlist ID from the URL (everything after "list=")
            playlist_id = playlist_url.split("list=")[-1].split("&")[0]

            # Fetch full playlist metadata (no song limit)
            playlist = ytmusic.get_playlist(playlist_id, limit=None)

            # Create folder for the playlist
            playlist_name = sanitize_name(playlist['title'])
            playlist_folder = os.path.join(base_dir, playlist_name)
            os.makedirs(playlist_folder, exist_ok=True)

            # Extract all track info
            tracks = playlist['tracks']
            total_songs = len(tracks)

            # --- Resolve album genres (iTunes Search API, cached locally) ---
            genre_by_title = self.resolve_album_genres(tracks)
            if genre_by_title and not HAS_MUTAGEN:
                self.log("⚠️ mutagen is not installed - genre tags will be skipped (pip install mutagen).")

            # --- Optionally re-tag already-downloaded files (no re-download) ---
            retagged_count = 0
            if self.retag_existing_var.get():
                retagged_count = self.retag_existing_mp3s(playlist_folder, genre_by_title)

            # Counters for summary
            downloaded_count = 0
            already_present_count = 0
            no_video_count = 0
            failed_count = 0
            genre_count = 0

            # Loop through every song in the playlist
            for idx, track in enumerate(tracks, start=1):
                song_title = sanitize_name(track['title'])
                file_path = os.path.join(playlist_folder, f"{song_title}.mp3")

                # ✅ Skip if file already exists
                if os.path.exists(file_path):
                    self.log(f"[{idx:3d} / {total_songs}] Already exists, skipping: {song_title}")
                    already_present_count += 1
                    continue

                # ❌ Skip if no videoId available
                video_id = track.get('videoId')
                if not video_id:
                    self.log(f"[{idx:3d} / {total_songs}] ⚠️ No video found, skipping: {song_title}")
                    no_video_count += 1
                    continue

                # Build full YouTube URL for the track
                video_url = f"https://www.youtube.com/watch?v={video_id}"
                self.log(f"[{idx:3d} / {total_songs}] Downloading: {song_title}")

                # Genre for this track's album (resolved during the lookup pass)
                genre = genre_by_title.get(normalize_for_match(track.get('title', '')))

                # Snapshot the ctimes of existing mp3s so we can tell which file
                # yt-dlp actually wrote afterwards - either a brand-new file or an
                # existing one it re-processed (yt-dlp names files after the video
                # title, which can differ from the playlist entry title).
                # NOTE: ctime (not mtime) - yt-dlp's ffmpeg postprocessors reset the
                # output's mtime to the oldest input's mtime, so a rewritten file
                # keeps its original mtime; ctime always changes on write/rename.
                ctimes_before = {}
                if os.path.isdir(playlist_folder):
                    for fname in os.listdir(playlist_folder):
                        if fname.lower().endswith(".mp3"):
                            ctimes_before[fname] = os.stat(os.path.join(playlist_folder, fname)).st_ctime

                # yt-dlp command → best audio, convert to MP3, embed metadata + cropped square thumbnail
                command_download = [
                    "yt-dlp",
                    "-f", "bestaudio",
                    "--extract-audio",
                    "--audio-format", "mp3",
                    "--embed-metadata",
                    "--embed-thumbnail",
                    "--convert-thumbnail", "jpg",
                    "--ppa", "ThumbnailsConvertor+FFmpeg_o:-c:v mjpeg -qmin 1 -qscale:v 1 -vf crop=\"'if(gt(ih,iw),iw,ih)':'if(gt(iw,ih),ih,iw)'\"",
                    "-o", os.path.join(playlist_folder, "%(title)s.%(ext)s"),  # Save as song title
                    video_url
                ]

                # Run download process (retry once on transient failures like HTTP 403)
                result = None
                for attempt in (1, 2):
                    result = subprocess.run(command_download)
                    if result.returncode == 0:
                        break
                    if attempt == 1:
                        self.log(f"    ⚠️ Download failed, retrying: {song_title}")
                        time.sleep(1)
                if result is None or result.returncode != 0:
                    self.log(f"    ❌ Download failed: {song_title}")
                    failed_count += 1
                    continue

                if genre:
                    # Tag every mp3 that yt-dlp created or re-wrote during this run
                    tagged_any = False
                    for fname in sorted(os.listdir(playlist_folder)):
                        if not fname.lower().endswith(".mp3"):
                            continue
                        fpath = os.path.join(playlist_folder, fname)
                        ctime_before = ctimes_before.get(fname)
                        if ctime_before is None or abs(os.stat(fpath).st_ctime - ctime_before) > 1e-6:
                            if self.tag_genre(fpath, genre):
                                tagged_any = True
                    if tagged_any:
                        genre_count += 1
                        self.log(f"    🏷️ Genre set: {genre}")

                downloaded_count += 1

            # Summary after playlist download
            skipped_total = already_present_count + no_video_count

            self.log("\n✅ Playlist download completed!")
            self.log(f"Playlist: {playlist_name}")
            self.log(f"Total songs in playlist: {total_songs}")
            self.log(f"Downloaded this run: {downloaded_count}")
            self.log(f"Already in folder: {already_present_count}")
            self.log(f"Skipped (no video found): {no_video_count}")
            self.log(f"Failed: {failed_count}")
            self.log(f"Total skipped: {skipped_total}")
            if genre_count or retagged_count:
                self.log(f"Genre tagged: {genre_count + retagged_count} file(s)")

        except Exception as e:
            self.log(f"\n❌ An error occurred: {str(e)}")

        finally:
            # Re-enable button when finished and revert colors back to normal
            self.start_btn.config(state=tk.NORMAL, bg="#4CAF50", fg="black")


# 🔹 Script entry point
def main():
    root = tk.Tk()
    app = YTMusicDownloaderApp(root)
    root.mainloop()


# 🔹 Run script
if __name__ == "__main__":
    main()
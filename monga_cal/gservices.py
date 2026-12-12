import os
import re
import json
import time
import logging
import threading
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from typing import List, Optional, Dict, Any
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from monga_cal.models import Task, CalendarSlot, ScheduledBlock, TaskCompletionRecord
from monga_cal.config import config

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/calendar",
]

MONGA_BLOCK_PREFIX = "📌 "
CACHE_TTL_SECONDS = 120

class GoogleServicesManager:
    def __init__(self):
        self._api_lock = threading.RLock()
        self.creds = None
        self.tasks_service = None
        self.calendar_service = None
        self.tasks_list_id = None
        self.tasks_calendar_id: Optional[str] = None
        self.auth_error: Optional[str] = None
        self._active_flow: Optional[InstalledAppFlow] = None
        self._code_verifier: Optional[str] = None
        self._expected_state: Optional[str] = None
        
        try:
            self.tz_info = ZoneInfo(config.google.timezone)
        except Exception:
            self.tz_info = ZoneInfo("UTC")

        self._connected = False
        self._tasks_cache: Optional[List[Task]] = None
        self._tasks_cache_time: float = 0.0
        self._events_cache: Optional[List[CalendarSlot]] = None
        self._events_cache_key: Optional[str] = None
        self._events_cache_time: float = 0.0

        self._authenticate()

    def _write_secure_file(self, filepath: str, content: str):
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            os.chmod(filepath, 0o600)
        except Exception:
            pass

    def invalidate_cache(self):
        with self._api_lock:
            self._tasks_cache = None
            self._events_cache = None
            self._events_cache_key = None

    def _handle_api_error(self, exc: Exception, context: str = "Google API"):
        """Detect revoked/expired OAuth grants during API calls and mark disconnected so UI prompts reconnect."""
        err_str = str(exc)
        err_low = err_str.lower()
        is_auth_err = (
            type(exc).__name__ == "RefreshError"
            or "invalid_grant" in err_low
            or "token has been expired or revoked" in err_low
            or "invalid_client" in err_low
            or "invalid credentials" in err_low
        )
        if is_auth_err:
            with self._api_lock:
                self._connected = False
                self.creds = None
                self.tasks_service = None
                self.calendar_service = None
                self.tasks_list_id = None
                self.tasks_calendar_id = None
                self.auth_error = f"OAuth token expired or revoked ({err_str}). Please reconnect."
                try:
                    if os.path.exists("token.json"):
                        os.rename("token.json", "token.json.expired")
                except Exception:
                    pass
            logger.warning(f"Auth failure during {context}: marked Google Workspace disconnected.")

    def _authenticate(self, force: bool = False):
        with self._api_lock:
            if self._connected and self.creds and self.creds.valid and not force:
                return

            self.auth_error = None
            if os.path.exists("token.json"):
                try:
                    self.creds = Credentials.from_authorized_user_file("token.json", SCOPES)
                except Exception as e:
                    logger.warning(f"Failed to load token.json: {e}")
                    self.auth_error = f"Failed to load token.json: {e}"

            if self.creds and not self.creds.valid:
                if self.creds.expired and self.creds.refresh_token:
                    try:
                        self.creds.refresh(Request())
                        self._write_secure_file("token.json", self.creds.to_json())
                        self.auth_error = None
                    except Exception as e:
                        logger.warning(f"Failed to refresh OAuth token: {e}")
                        self.auth_error = f"OAuth token expired or revoked ({e}). Please re-authenticate."
                        self.creds = None
                        try:
                            if os.path.exists("token.json"):
                                os.rename("token.json", "token.json.expired")
                        except Exception:
                            pass
                else:
                    self.auth_error = "OAuth token invalid or missing refresh token."
                    self.creds = None
            elif not self.creds:
                self.auth_error = "No token.json found. Please authenticate with Google."

            if self.creds and self.creds.valid:
                try:
                    self.tasks_service = build("tasks", "v1", credentials=self.creds)
                    self.calendar_service = build("calendar", "v3", credentials=self.creds)
                    self._connected = True
                    self.auth_error = None
                    logger.info("Connected to Google Tasks & Google Calendar APIs successfully.")
                except Exception as e:
                    logger.error(f"Error building Google API clients: {e}")
                    self._connected = False
                    self.auth_error = f"Error connecting to Google APIs: {e}"
            else:
                self._connected = False

    def get_authorization_url(self, redirect_uri: str) -> Optional[str]:
        if not os.path.exists("credentials.json"):
            logger.error("credentials.json not found in workspace root.")
            return None

        with self._api_lock:
            try:
                flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES, redirect_uri=redirect_uri)
                auth_url, state = flow.authorization_url(prompt="consent", access_type="offline", include_granted_scopes="true")
                self._active_flow = flow
                self._code_verifier = getattr(flow, "code_verifier", None)
                self._expected_state = state

                state_data = {
                    "code_verifier": self._code_verifier,
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "created_at": time.time()
                }
                try:
                    self._write_secure_file(".oauth_state.json", json.dumps(state_data))
                except Exception as ex:
                    logger.warning(f"Failed to persist .oauth_state.json: {ex}")

                logger.info("Generated Google OAuth authorization URL with persisted PKCE verifier.")
                return auth_url
            except Exception as e:
                logger.error(f"Error generating OAuth authorization URL: {e}")
                return None

    def complete_oauth_flow(self, code: str, redirect_uri: Optional[str] = None, state: Optional[str] = None) -> bool:
        if not os.path.exists("credentials.json"):
            logger.error("credentials.json not found in workspace root.")
            return False

        with self._api_lock:
            try:
                saved_verifier = self._code_verifier
                saved_redirect_uri = redirect_uri or "http://localhost:8000/api/auth/callback"
                expected_state = self._expected_state

                if os.path.exists(".oauth_state.json"):
                    try:
                        with open(".oauth_state.json", "r", encoding="utf-8") as f:
                            saved_state = json.load(f)
                            saved_verifier = saved_state.get("code_verifier") or saved_verifier
                            saved_redirect_uri = saved_state.get("redirect_uri") or saved_redirect_uri
                            expected_state = saved_state.get("state") or expected_state
                    except Exception as ex:
                        logger.warning(f"Failed to load .oauth_state.json: {ex}")

                if state is not None and expected_state and state != expected_state:
                    self.auth_error = "OAuth state mismatch (CSRF check failed)."
                    logger.error(self.auth_error)
                    return False

                flow = self._active_flow
                if not flow:
                    flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES, redirect_uri=saved_redirect_uri)
                elif saved_redirect_uri:
                    flow.redirect_uri = saved_redirect_uri

                if saved_verifier:
                    flow.code_verifier = saved_verifier

                flow.fetch_token(code=code)
                self.creds = flow.credentials
                self._write_secure_file("token.json", self.creds.to_json())

                try:
                    if os.path.exists(".oauth_state.json"):
                        os.remove(".oauth_state.json")
                except Exception:
                    pass
                self._expected_state = None

                self.tasks_list_id = None
                self.tasks_calendar_id = None
                self.invalidate_cache()
                self._authenticate(force=True)
                logger.info("Successfully re-authenticated with Google OAuth and saved fresh token.json!")
                return self._connected
            except Exception as e:
                logger.error(f"Error completing OAuth flow: {e}")
                self.auth_error = f"Failed to exchange OAuth code: {e}"
                return False

    def add_custom_task(self, task: Task) -> str:
        self.invalidate_cache()
        with self._api_lock:
            if not self._connected:
                self._authenticate()

            if not self._connected or not self.tasks_service:
                logger.error(f"Cannot add task '{task.title}': Google Tasks API is not connected ({self.auth_error})")
                return task.id

            list_id = self.get_or_create_monga_list_id()
            try:
                body: Dict[str, Any] = {
                    "title": task.title,
                    "notes": task.notes or "",
                }
                if task.due:
                    due_date_str = task.due.date().isoformat() if isinstance(task.due, datetime) else str(task.due)[:10]
                    body["due"] = f"{due_date_str}T00:00:00.000Z"
                res = self.tasks_service.tasks().insert(tasklist=list_id, body=body).execute()
                new_id = res.get("id", task.id)
                logger.info(f"Created Google Task '{task.title}' with ID {new_id} in list '{config.google.tasks_list_name}'.")
                return new_id
            except Exception as e:
                logger.error(f"Error creating Google Task: {e}")
                self._handle_api_error(e, "add_custom_task")
                return task.id

    def get_or_create_monga_list_id(self) -> str:
        with self._api_lock:
            if self.tasks_list_id:
                return self.tasks_list_id

            if not self._connected:
                self._authenticate()

            if not self._connected or not self.tasks_service:
                logger.error(f"Cannot get/create Google Tasks list: Google API not connected ({self.auth_error})")
                return "@default"

            target_name = config.google.tasks_list_name
            try:
                results = self.tasks_service.tasklists().list(maxResults=100).execute()
                items = results.get("items", [])
                for item in items:
                    if item.get("title") == target_name:
                        self.tasks_list_id = item.get("id")
                        logger.info(f"Found dedicated Google Tasks list '{target_name}' (ID: {self.tasks_list_id})")
                        return self.tasks_list_id

                res = self.tasks_service.tasklists().insert(body={"title": target_name}).execute()
                self.tasks_list_id = res.get("id")
                logger.info(f"Created new dedicated Google Tasks list '{target_name}' (ID: {self.tasks_list_id})")
                return self.tasks_list_id
            except Exception as e:
                logger.error(f"Error finding/creating Google Tasks list '{target_name}': {e}")
                self._handle_api_error(e, "get_or_create_monga_list_id")
                return "@default"

    def get_or_create_tasks_calendar_id(self, db=None) -> Optional[str]:
        """Find or create the dedicated secondary Google Calendar for AI-scheduled task blocks."""
        with self._api_lock:
            if self.tasks_calendar_id:
                return self.tasks_calendar_id

            if not self._connected:
                self._authenticate()

            if not self._connected or not self.calendar_service:
                logger.error(f"Cannot resolve tasks calendar: Google API not connected ({self.auth_error})")
                return None

            target_name = (config.google.tasks_calendar_name or "Monga Cal Tasks").strip()
            saved_id = config.google.tasks_calendar_id
            if not saved_id and db is not None:
                try:
                    saved_id = db.get_setting("tasks_calendar_id")
                except Exception as ex:
                    logger.warning(f"Could not read tasks_calendar_id from DB: {ex}")

            try:
                calendars = []
                page_token = None
                while True:
                    res = self.calendar_service.calendarList().list(
                        maxResults=250,
                        pageToken=page_token,
                    ).execute()
                    calendars.extend(res.get("items", []))
                    page_token = res.get("nextPageToken")
                    if not page_token:
                        break

                # 1. Match previously saved ID if it still exists and isn't primary
                if saved_id and saved_id != "primary":
                    for cal in calendars:
                        if cal.get("id") == saved_id and not cal.get("primary"):
                            self.tasks_calendar_id = saved_id
                            logger.info(f"Using saved dedicated tasks calendar '{cal.get('summary')}' (ID: {saved_id})")
                            return self.tasks_calendar_id

                # 2. Match existing secondary calendar by summary name
                for cal in calendars:
                    if cal.get("primary"):
                        continue
                    if (cal.get("summary") or "").strip().lower() == target_name.lower():
                        cal_id = cal.get("id")
                        self.tasks_calendar_id = cal_id
                        if db is not None and cal_id:
                            try:
                                db.save_setting("tasks_calendar_id", cal_id)
                            except Exception:
                                pass
                        logger.info(f"Found existing dedicated tasks calendar '{target_name}' (ID: {cal_id})")
                        return self.tasks_calendar_id

                # 3. Create brand-new secondary Google Calendar so user can toggle tasks on/off independently
                created = self.calendar_service.calendars().insert(
                    body={
                        "summary": target_name,
                        "description": "AI-scheduled focus task blocks managed by Monga Cal. Toggle on/off freely in Google Calendar.",
                        "timeZone": config.google.timezone,
                    }
                ).execute()
                cal_id = created.get("id")
                if not cal_id:
                    logger.error("Google Calendar API created calendar without returning an id.")
                    return None

                # Select and style nicely in user's CalendarList (best-effort)
                try:
                    self.calendar_service.calendarList().patch(
                        calendarId=cal_id,
                        body={"colorId": "9", "selected": True},
                    ).execute()
                except Exception as style_ex:
                    logger.debug(f"Optional calendarList style patch skipped: {style_ex}")

                self.tasks_calendar_id = cal_id
                if db is not None:
                    try:
                        db.save_setting("tasks_calendar_id", cal_id)
                    except Exception:
                        pass
                logger.info(f"Created new dedicated Google Calendar '{target_name}' (ID: {cal_id})")
                return self.tasks_calendar_id

            except Exception as e:
                logger.error(f"Error finding/creating dedicated tasks calendar '{target_name}': {e}")
                self._handle_api_error(e, "get_or_create_tasks_calendar_id")
                return None

    def cleanup_legacy_primary_blocks(self, db=None) -> int:
        """Removes legacy Monga Cal 📌 blocks from the user's primary calendar after migrating to the dedicated calendar."""
        with self._api_lock:
            if not self._connected:
                self._authenticate()

            if not self._connected or not self.calendar_service:
                return 0

            primary_id = config.google.calendar_id or "primary"
            target_id = self.get_or_create_tasks_calendar_id(db=db)
            if not target_id or target_id == primary_id:
                return 0

            try:
                start_search = (datetime.now(self.tz_info) - timedelta(days=7)).isoformat()
                end_search = (datetime.now(self.tz_info) + timedelta(days=30)).isoformat()

                legacy_ids: List[str] = []
                page_token = None
                while True:
                    res = self.calendar_service.events().list(
                        calendarId=primary_id,
                        timeMin=start_search,
                        timeMax=end_search,
                        singleEvents=True,
                        maxResults=250,
                        pageToken=page_token,
                    ).execute()
                    for ev in res.get("items", []):
                        priv = ev.get("extendedProperties", {}).get("private", {})
                        summary = ev.get("summary", "")
                        if priv.get("monga_block") == "true" or summary.startswith(MONGA_BLOCK_PREFIX):
                            if ev.get("id"):
                                legacy_ids.append(ev["id"])
                    page_token = res.get("nextPageToken")
                    if not page_token:
                        break

                if legacy_ids:
                    def batch_cb(req_id, resp, exc):
                        if exc is not None:
                            logger.warning(f"Primary cleanup batch #{req_id} error: {exc}")

                    chunk_size = 5
                    for i in range(0, len(legacy_ids), chunk_size):
                        chunk = legacy_ids[i:i + chunk_size]
                        batch = self.calendar_service.new_batch_http_request(callback=batch_cb)
                        for idx, ev_id in enumerate(chunk):
                            batch.add(
                                self.calendar_service.events().delete(calendarId=primary_id, eventId=ev_id),
                                request_id=str(i + idx),
                            )
                        batch.execute()
                        if i + chunk_size < len(legacy_ids):
                            time.sleep(0.3)

                    logger.info(f"Cleaned up {len(legacy_ids)} legacy Monga Cal blocks from primary calendar.")

                if db is not None:
                    try:
                        db.save_setting("primary_blocks_cleaned_at", datetime.now().isoformat())
                    except Exception:
                        pass
                return len(legacy_ids)
            except Exception as e:
                logger.error(f"Error cleaning up legacy primary calendar blocks: {e}")
                self._handle_api_error(e, "cleanup_legacy_primary_blocks")
                return 0

    def fetch_tasks(self) -> List[Task]:
        with self._api_lock:
            now_time = time.time()
            if self._tasks_cache is not None and (now_time - self._tasks_cache_time) < CACHE_TTL_SECONDS:
                logger.info(f"Returning cached Google Tasks ({len(self._tasks_cache)} tasks, age: {int(now_time - self._tasks_cache_time)}s)")
                return self._tasks_cache

            if not self._connected:
                self._authenticate()

            if not self._connected or not self.tasks_service:
                logger.error(f"Cannot fetch Google Tasks: Google API not connected ({self.auth_error})")
                return []

            list_id = self.get_or_create_monga_list_id()
            tasks: List[Task] = []
            try:
                items = []
                page_token = None
                while True:
                    results = self.tasks_service.tasks().list(
                        tasklist=list_id,
                        showCompleted=False,
                        showHidden=False,
                        maxResults=100,
                        pageToken=page_token,
                    ).execute()
                    items.extend(results.get("items", []))
                    page_token = results.get("nextPageToken")
                    if not page_token:
                        break

                for item in items:
                    task_id = item.get("id")
                    title = item.get("title", "Untitled Task")
                    notes = item.get("notes", "")
                    due_str = item.get("due")
                    due_dt = None
                    if due_str:
                        try:
                            due_dt = datetime.fromisoformat(due_str.replace("Z", "+00:00")).replace(tzinfo=None)
                        except Exception:
                            pass

                    tasks.append(
                        Task(
                            id=task_id,
                            title=title,
                            notes=notes,
                            list_name=config.google.tasks_list_name,
                            due=due_dt,
                            priority_raw=5,
                        )
                    )
                logger.info(f"Fetched {len(tasks)} tasks from dedicated Google Tasks list '{config.google.tasks_list_name}'.")
                self._tasks_cache = tasks
                self._tasks_cache_time = now_time
            except Exception as e:
                logger.error(f"Error fetching Google Tasks from list '{config.google.tasks_list_name}': {e}")
                self._handle_api_error(e, "fetch_tasks")
                return []

            return tasks

    def sync_completed_tasks_from_google(self, db) -> int:
        with self._api_lock:
            if not self._connected:
                self._authenticate()

            if not self._connected or not self.tasks_service:
                return 0

            list_id = self.get_or_create_monga_list_id()
            imported_count = 0
            try:
                items = []
                page_token = None
                while True:
                    results = self.tasks_service.tasks().list(
                        tasklist=list_id,
                        showCompleted=True,
                        showHidden=True,
                        maxResults=100,
                        pageToken=page_token,
                    ).execute()
                    items.extend(results.get("items", []))
                    page_token = results.get("nextPageToken")
                    if not page_token:
                        break

                for item in items:
                    if item.get("status") == "completed":
                        task_id = item.get("id")
                        if task_id and not db.is_task_completed(task_id):
                            title = item.get("title", "Completed Task")
                            completed_str = item.get("completed")
                            comp_dt = datetime.now()
                            if completed_str:
                                try:
                                    comp_dt = datetime.fromisoformat(completed_str.replace("Z", "+00:00"))
                                except Exception:
                                    pass
                            
                            rec = TaskCompletionRecord(
                                task_id=task_id,
                                title=title,
                                estimated_minutes=30,
                                actual_minutes=30,
                                completed_at=comp_dt.replace(tzinfo=None) if comp_dt.tzinfo else comp_dt
                            )
                            db.record_completion(rec)
                            imported_count += 1
                            logger.info(f"Imported completed task from Google Tasks: '{title}' (ID: {task_id})")

            except Exception as e:
                logger.error(f"Error syncing completed tasks from Google Tasks: {e}")
                self._handle_api_error(e, "sync_completed_tasks_from_google")

            return imported_count

    def fetch_fixed_events(self, start_dt: datetime, end_dt: datetime) -> List[CalendarSlot]:
        with self._api_lock:
            now_time = time.time()
            cache_key = f"{config.google.calendar_id}_{start_dt.isoformat()}_{end_dt.isoformat()}"
            if self._events_cache is not None and self._events_cache_key == cache_key and (now_time - self._events_cache_time) < CACHE_TTL_SECONDS:
                logger.info(f"Returning cached Google Calendar events ({len(self._events_cache)} events)")
                return self._events_cache

            if not self._connected:
                self._authenticate()

            if not self._connected or not self.calendar_service:
                logger.error(f"Cannot fetch Google Calendar events: Google API not connected ({self.auth_error})")
                return []

            slots: List[CalendarSlot] = []
            try:
                t_min_dt = datetime.combine(start_dt.date(), datetime.min.time()).replace(tzinfo=self.tz_info)
                t_max_dt = datetime.combine(end_dt.date(), datetime.max.time()).replace(tzinfo=self.tz_info)

                events = []
                page_token = None
                while True:
                    events_result = self.calendar_service.events().list(
                        calendarId=config.google.calendar_id,
                        timeMin=t_min_dt.isoformat(),
                        timeMax=t_max_dt.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                        maxResults=250,
                        pageToken=page_token,
                    ).execute()
                    events.extend(events_result.get("items", []))
                    page_token = events_result.get("nextPageToken")
                    if not page_token:
                        break

                ooo_pattern = re.compile(r"\b(out of office|ooo|vacation|pto|all-day off|day off)\b", re.IGNORECASE)

                for event in events:
                    if event.get("status") == "cancelled":
                        continue

                    summary = event.get("summary", "")
                    if summary.startswith(MONGA_BLOCK_PREFIX) or "monga_block" in event.get("extendedProperties", {}).get("private", {}):
                        continue

                    # Skip "Free" (transparent) events and non-blocking event types (birthdays, working locations)
                    if event.get("transparency") == "transparent":
                        continue
                    event_type = event.get("eventType", "default")
                    if event_type in ("birthday", "workingLocation"):
                        continue

                    start_obj = event.get("start", {})
                    end_obj = event.get("end", {})
                    is_all_day = ("date" in start_obj and "dateTime" not in start_obj)

                    # Informational all-day banners (e.g. "Priority Re-Enrollment Period", "Winter Break")
                    # should NOT wipe out 14 days of work slots unless explicitly OOO/Vacation/PTO.
                    if is_all_day:
                        is_blocking_ooo = (
                            event_type == "outOfOffice"
                            or bool(ooo_pattern.search(summary))
                        )
                        if not is_blocking_ooo:
                            logger.debug(f"Skipping non-blocking all-day banner: '{summary}'")
                            continue

                    start = start_obj.get("dateTime") or start_obj.get("date")
                    end = end_obj.get("dateTime") or end_obj.get("date")

                    if start and end:
                        try:
                            dtstart = datetime.fromisoformat(start.replace("Z", "+00:00"))
                            dtend = datetime.fromisoformat(end.replace("Z", "+00:00"))

                            if dtstart.tzinfo:
                                dtstart = dtstart.astimezone(self.tz_info).replace(tzinfo=None)
                            else:
                                dtstart = datetime.combine(dtstart.date(), datetime.min.time())

                            if dtend.tzinfo:
                                dtend = dtend.astimezone(self.tz_info).replace(tzinfo=None)
                            else:
                                # RFC 5545 / Google Calendar all-day end.date is exclusive; subtract 1 day
                                inclusive_end_date = max(dtstart.date(), dtend.date() - timedelta(days=1)) if is_all_day else dtend.date()
                                dtend = datetime.combine(inclusive_end_date, datetime.max.time())

                            slots.append(
                                CalendarSlot(
                                    start=dtstart,
                                    end=dtend,
                                    is_fixed=True,
                                    title=summary or "Calendar Event",
                                    event_uid=event.get("id"),
                                )
                            )
                        except Exception as ex:
                            logger.warning(f"Error parsing fixed event '{summary}': {ex}")

                self._events_cache = slots
                self._events_cache_key = cache_key
                self._events_cache_time = now_time
                logger.info(f"Successfully fetched {len(slots)} fixed events from Google Calendar.")
            except Exception as e:
                logger.error(f"Error fetching Google Calendar events: {e}")
                self._handle_api_error(e, "fetch_fixed_events")
                return []

            return slots

    def sync_scheduled_blocks(self, blocks: List[ScheduledBlock], db=None) -> bool:
        """NATIVE GOOGLE API BATCH SYNC: Writes scheduled task blocks to dedicated secondary calendar ('Monga Cal Tasks')."""
        with self._api_lock:
            if not self._connected:
                self._authenticate()

            if not self._connected or not self.calendar_service:
                logger.error(f"Cannot sync schedule blocks to Google Calendar: Google API not connected ({self.auth_error})")
                return False

            target_cal_id = self.get_or_create_tasks_calendar_id(db=db)
            if not target_cal_id:
                logger.error("Cannot sync schedule blocks: dedicated tasks calendar could not be resolved.")
                return False

            t0 = time.time()
            try:
                start_search = (datetime.now(self.tz_info) - timedelta(days=1)).isoformat()
                end_search = (datetime.now(self.tz_info) + timedelta(days=14)).isoformat()

                existing_events = []
                page_token = None
                while True:
                    events_result = self.calendar_service.events().list(
                        calendarId=target_cal_id,
                        timeMin=start_search,
                        timeMax=end_search,
                        singleEvents=True,
                        maxResults=250,
                        pageToken=page_token,
                    ).execute()
                    existing_events.extend(events_result.get("items", []))
                    page_token = events_result.get("nextPageToken")
                    if not page_token:
                        break

                existing_by_task_id: Dict[str, Dict[str, Any]] = {}
                for ev in existing_events:
                    priv = ev.get("extendedProperties", {}).get("private", {})
                    t_id = priv.get("monga_task_id")
                    summary = ev.get("summary", "")
                    if t_id:
                        existing_by_task_id[t_id] = ev
                    elif summary.startswith(MONGA_BLOCK_PREFIX):
                        existing_by_task_id[summary] = ev

                tasks_to_run = []
                matched_task_ids = set()

                for b in blocks:
                    summary = f"{MONGA_BLOCK_PREFIX}{b.task_title}"
                    matched_task_ids.add(b.task_id)
                    existing_ev = existing_by_task_id.get(b.task_id) or existing_by_task_id.get(summary)

                    event_body = {
                        "summary": summary,
                        "description": f"Scheduled by Monga Cal AI.\nPriority Score: {b.priority_score}\nEnergy: {b.energy}\nDirective: {b.manager_directive}",
                        "start": {
                            "dateTime": b.start.isoformat(),
                            "timeZone": config.google.timezone
                        },
                        "end": {
                            "dateTime": b.end.isoformat(),
                            "timeZone": config.google.timezone
                        },
                        "extendedProperties": {
                            "private": {
                                "monga_task_id": b.task_id,
                                "monga_block": "true"
                            }
                        }
                    }

                    if existing_ev:
                        ex_id = existing_ev["id"]
                        ex_start = existing_ev.get("start", {}).get("dateTime", "")
                        ex_end = existing_ev.get("end", {}).get("dateTime", "")

                        if ex_start.startswith(b.start.isoformat()[:16]) and ex_end.startswith(b.end.isoformat()[:16]):
                            continue
                        else:
                            tasks_to_run.append(("patch", ex_id, event_body))
                    else:
                        tasks_to_run.append(("insert", None, event_body))

                for key, ev in existing_by_task_id.items():
                    priv = ev.get("extendedProperties", {}).get("private", {})
                    t_id = priv.get("monga_task_id")
                    if t_id and t_id not in matched_task_ids:
                        tasks_to_run.append(("delete", ev["id"], None))

                if tasks_to_run:
                    def batch_callback(request_id, response, exception):
                        if exception is not None:
                            logger.warning(f"Batch request #{request_id} error: {exception}")

                    chunk_size = 5
                    for i in range(0, len(tasks_to_run), chunk_size):
                        chunk = tasks_to_run[i:i + chunk_size]
                        batch = self.calendar_service.new_batch_http_request(callback=batch_callback)
                        for idx, (op_type, ev_id, body) in enumerate(chunk):
                            if op_type == "insert":
                                req = self.calendar_service.events().insert(calendarId=target_cal_id, body=body)
                            elif op_type == "patch":
                                req = self.calendar_service.events().patch(calendarId=target_cal_id, eventId=ev_id, body=body)
                            elif op_type == "delete":
                                req = self.calendar_service.events().delete(calendarId=target_cal_id, eventId=ev_id)
                            batch.add(req, request_id=str(i + idx))
                        batch.execute()
                        if i + chunk_size < len(tasks_to_run):
                            time.sleep(0.3)

                    logger.info(f"Native Google API Batch Sync to '{config.google.tasks_calendar_name}': Executed {len(tasks_to_run)} operations for {len(blocks)} blocks in {round(time.time() - t0, 3)}s.")
                else:
                    logger.info(f"Differential Batch Sync to '{config.google.tasks_calendar_name}': All {len(blocks)} blocks up to date. (0 API calls made in {round(time.time() - t0, 3)}s)")

                # One-time automatic migration: remove legacy 📌 blocks from primary calendar
                if db is not None and target_cal_id != (config.google.calendar_id or "primary"):
                    try:
                        if not db.get_setting("primary_blocks_cleaned_at"):
                            self.cleanup_legacy_primary_blocks(db=db)
                    except Exception as clean_ex:
                        logger.warning(f"Primary calendar cleanup deferred: {clean_ex}")

                return True
            except Exception as e:
                logger.error(f"Error executing native Google API batch sync: {e}")
                self._handle_api_error(e, "sync_scheduled_blocks")
                return False

    @staticmethod
    def _is_local_only_task_id(task_id: str) -> bool:
        """Returns True for local Kanban/macro IDs that do not exist in Google Tasks."""
        if not task_id:
            return True
        if task_id.startswith(("kanban_proj_", "gtask-")):
            return True
        # Local Kanban UUIDs are 8-char hex strings; Google Task IDs are ~22+ chars
        if len(task_id) <= 10:
            return True
        return False

    def mark_task_complete(self, task_id: str) -> bool:
        if self._is_local_only_task_id(task_id):
            logger.info(f"Task '{task_id}' is local/Kanban-only; skipped Google Tasks patch.")
            return True

        self.invalidate_cache()
        with self._api_lock:
            if not self._connected:
                self._authenticate()

            if not self._connected or not self.tasks_service:
                logger.error(f"Cannot mark task complete: Google API not connected ({self.auth_error})")
                return False

            list_id = self.get_or_create_monga_list_id()
            try:
                self.tasks_service.tasks().patch(
                    tasklist=list_id,
                    task=task_id,
                    body={"status": "completed"}
                ).execute()
                logger.info(f"Marked task '{task_id}' complete in Google Tasks list '{config.google.tasks_list_name}'.")
                return True
            except Exception as e:
                logger.error(f"Error marking task complete in Google Tasks: {e}")
                self._handle_api_error(e, "mark_task_complete")
                return False

    def update_task_due(self, task_id: str, due_date: Optional[str]) -> bool:
        if self._is_local_only_task_id(task_id):
            logger.info(f"Task '{task_id}' is local/Kanban-only; skipped Google Tasks due patch.")
            return True

        normalized_due = None
        if due_date:
            try:
                parsed_date = date.fromisoformat(str(due_date).strip()[:10])
                normalized_due = f"{parsed_date.isoformat()}T00:00:00.000Z"
            except Exception as e:
                logger.error(f"Invalid due_date format '{due_date}': {e}")
                return False

        self.invalidate_cache()
        with self._api_lock:
            if not self._connected:
                self._authenticate()

            if not self._connected or not self.tasks_service:
                logger.error(f"Cannot update task due date: Google API not connected ({self.auth_error})")
                return False

            list_id = self.get_or_create_monga_list_id()
            try:
                body = {"due": normalized_due}
                self.tasks_service.tasks().patch(
                    tasklist=list_id,
                    task=task_id,
                    body=body
                ).execute()
                logger.info(f"Updated due date for task '{task_id}' to {due_date} in Google Tasks.")
                return True
            except Exception as e:
                logger.error(f"Error updating task due date in Google Tasks: {e}")
                self._handle_api_error(e, "update_task_due")
                return False

gservices_manager = GoogleServicesManager()

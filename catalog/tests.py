from __future__ import annotations

import io
import time
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory
from django.test import TestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from .context_processors import new_arrivals_context
from .models import Company, CompanyFollow, DiaryAccount, DiaryEntry, Movie, NewMovieArrival, NewsletterIssue, NewsletterItem, NewsletterItemSeen, Person, PersonFollow
from .related_links import build_movie_related_links, build_person_related_links
from .newsletter import parse_issue, publish_issue, split_newsletter_items, upsert_issue_from_raw_text
from .new_movie_helpers import (
	build_person_comeback_event_meta,
	get_person_active_info,
	get_person_comeback_info,
	get_person_first_release_date,
	get_person_last_release_date,
	filter_movie_ids_by_release_date,
	record_new_movie_arrivals,
)
from .services import (
	get_or_sync_company,
	get_or_sync_person,
	prefetch_company_filmography,
	prefetch_company_movies,
)
from .views.movie import _build_country_name_lookup, _build_crew_groups, _build_release_groups
from types import SimpleNamespace
from unittest.mock import Mock


class NewMovieHelpersTests(TestCase):
	def setUp(self) -> None:
		self.User = get_user_model()
		self.user = self.User.objects.create_user(username="nmh-user", password="testpass123")

	def _create_movie(self, mid: int) -> Movie:
		return Movie.objects.create(tmdb_id=mid, title=f"Test Movie {mid}")

	def test_record_new_movie_arrivals_allows_when_tmdb_empty(self) -> None:
		mid = 88888888
		movie = self._create_movie(mid)
		NewMovieArrival.objects.filter(user=self.user, movie=movie).delete()

		# TMDb returns empty changes payload
		stub = SimpleNamespace(get_movie_changes=lambda m: {})
		with patch('catalog.tmdb.TMDbClient.from_settings', return_value=stub):
			cnt = record_new_movie_arrivals(
				user=self.user,
				source_type='person',
				source_id=1,
				source_name='Test Person',
				old_movie_ids=set(),
				new_movie_ids={mid},
				role='actor',
				source_last_sync_at=None,
			)

		self.assertEqual(cnt, 1)
		self.assertEqual(NewMovieArrival.objects.filter(user=self.user, movie=movie).count(), 1)

	def test_record_new_movie_arrivals_allows_when_tmdb_raises(self) -> None:
		mid = 77777777
		movie = self._create_movie(mid)
		NewMovieArrival.objects.filter(user=self.user, movie=movie).delete()

		# TMDb client raises an exception
		bad = Mock()
		bad.get_movie_changes.side_effect = Exception("boom")
		with patch('catalog.tmdb.TMDbClient.from_settings', return_value=bad):
			cnt = record_new_movie_arrivals(
				user=self.user,
				source_type='person',
				source_id=1,
				source_name='Test Person',
				old_movie_ids=set(),
				new_movie_ids={mid},
				role='actor',
				source_last_sync_at=None,
			)

		self.assertEqual(cnt, 1)
		self.assertEqual(NewMovieArrival.objects.filter(user=self.user, movie=movie).count(), 1)

	def test_filter_movie_ids_by_release_date_keeps_recent_and_undated(self) -> None:
		movie_ids = {1, 2, 3}
		release_dates = {1: "2023-01-01", 2: "2026-05-01", 3: ""}

		filtered = filter_movie_ids_by_release_date(movie_ids, release_dates, not_before=date(2025, 1, 1))

		self.assertEqual(filtered, {2, 3})


class SyncAllFollowedArrivalTests(TestCase):
	def test_stale_person_refresh_does_not_replace_arrival_baseline(self) -> None:
		from .views.sync_jobs import _run_sync_all_followed_job, _sync_job_set

		user = get_user_model().objects.create_user(username="sync-arrivals-user", password="pw")
		existing_credit = {
			"id": 101,
			"title": "Existing Film",
			"media_type": "movie",
			"release_date": "2020-01-01",
		}
		new_credit = {
			"id": 202,
			"title": "Upcoming Film",
			"media_type": "movie",
			"release_date": "2099-01-01",
		}
		fresh_credits = {"cast": [existing_credit, new_credit], "crew": []}
		person = Person.objects.create(
			tmdb_id=77,
			name="Followed Person",
			tmdb_raw={},
			tmdb_credits_raw={"cast": [existing_credit], "crew": []},
		)
		PersonFollow.objects.create(user=user, person=person, role="Actor")

		def sync_person(tmdb_id: int, *, force: bool = False) -> Person:
			# A stale non-forced lookup refreshes the database before the sync
			# job captures its baseline in the regression scenario.
			person_to_sync = Person.objects.get(tmdb_id=tmdb_id)
			if not force:
				person_to_sync.tmdb_credits_raw = fresh_credits
				person_to_sync.save(update_fields=["tmdb_credits_raw", "updated_at"])
			else:
				person_to_sync.tmdb_credits_raw = fresh_credits
				person_to_sync.tmdb_last_sync_at = timezone.now()
				person_to_sync.save(update_fields=["tmdb_credits_raw", "tmdb_last_sync_at", "updated_at"])
			return person_to_sync

		job_id = uuid4()
		_sync_job_set(job_id, {"job_id": str(job_id), "user_id": user.id, "status": "running"})
		try:
			with (
				patch("catalog.views.sync_jobs.get_or_sync_person", side_effect=sync_person) as sync_mock,
				patch(
					"catalog.tmdb.TMDbClient.from_settings",
					return_value=SimpleNamespace(get_movie_changes=lambda movie_id: {}),
				),
			):
				_run_sync_all_followed_job(
					job_id=job_id,
					user_id=user.id,
					person_ids=[person.tmdb_id],
					company_ids=[],
					max_company_pages=None,
					sync_scope="all",
				)

			self.assertEqual(sync_mock.call_args_list, [((person.tmdb_id,), {"force": True})])
			arrival = NewMovieArrival.objects.get(user=user, movie__tmdb_id=new_credit["id"])
			self.assertEqual(arrival.movie.tmdb_id, new_credit["id"])
		finally:
			cache.delete(f"syncjob:v1:{job_id}")


class ConnectPageTests(TestCase):
	def setUp(self) -> None:
		self.User = get_user_model()
		self.user = self.User.objects.create_user(username="connect-user", password="testpass123")
		self.client.force_login(self.user)

	def _make_person(self, *, tmdb_id: int, name: str, roles: list[str], external_ids: dict[str, str]) -> Person:
		return Person.objects.create(
			tmdb_id=tmdb_id,
			name=name,
			profile_path="",
			tmdb_raw={"credited_roles": roles, "external_ids": external_ids},
			tmdb_credits_raw={},
		)

	def _follow_person(self, person: Person, role: str) -> None:
		PersonFollow.objects.create(user=self.user, person=person, name=person.name, role=role)

	def test_connect_page_filters_by_role_and_external_id(self) -> None:
		director = self._make_person(
			tmdb_id=1,
			name="Direct Her",
			roles=["Director", "Writer"],
			external_ids={"instagram_id": "directher", "youtube_id": "@JosephKosinski"},
		)
		actor = self._make_person(
			tmdb_id=2,
			name="Act Her",
			roles=["Actor", "Producer"],
			external_ids={"twitter_id": "acther"},
		)
		crew = self._make_person(
			tmdb_id=3,
			name="Crew Her",
			roles=["Writer"],
			external_ids={"instagram_id": "crewher"},
		)
		wiki_crew = self._make_person(
			tmdb_id=4,
			name="Wiki Crew",
			roles=["Writer", "Producer"],
			external_ids={"wikidata_id": "Q123"},
		)
		composer = self._make_person(
			tmdb_id=5,
			name="Hans Zimmer",
			roles=["Actor", "Original Music Composer"],
			external_ids={"instagram_id": "hanszimmer"},
		)
		homepage_person = Person.objects.create(
			tmdb_id=6,
			name="Homepage Person",
			profile_path="",
			tmdb_raw={"credited_roles": ["Director"], "homepage": "https://example.com"},
			tmdb_credits_raw={},
		)
		studio_company = Company.objects.create(
			tmdb_id=7,
			name="Studio People",
			logo_path="",
			tmdb_raw={"homepage": "https://studio.example"},
		)

		self._follow_person(director, "Director")
		self._follow_person(actor, "Actor")
		self._follow_person(crew, "Writer")
		self._follow_person(wiki_crew, "Producer")
		self._follow_person(composer, "Original Music Composer")
		self._follow_person(homepage_person, "Director")
		CompanyFollow.objects.create(user=self.user, company=studio_company, name=studio_company.name)

		response = self.client.get(reverse("connect"), {"role": "director", "external": "instagram"})
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Direct Her")
		self.assertNotContains(response, "Act Her")
		self.assertNotContains(response, "Crew Her")
		self.assertNotContains(response, "Wiki Crew")
		self.assertNotContains(response, 'class="connect-person-role"')
		self.assertContains(response, "Instagram")
		self.assertContains(response, "@directher")
		self.assertContains(response, "Director")
		self.assertNotContains(response, "Instagram: @")
		self.assertNotContains(response, "Twitter")

		response = self.client.get(reverse("connect"), {"role": "actor", "external": "twitter"})
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'href="https://x.com/acther"')
		self.assertContains(response, "X")
		self.assertNotContains(response, "Twitter")

		response = self.client.get(reverse("connect"), {"role": "crew", "external": "wikidata"})
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Wiki Crew")
		self.assertNotContains(response, "Direct Her")
		self.assertNotContains(response, "Act Her")

		response = self.client.get(reverse("connect"), {"role": "crew", "external": "instagram"})
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Hans Zimmer")
		self.assertContains(response, "Original Music Composer")
		self.assertContains(response, 'class="connect-person-role"')

		response = self.client.get(reverse("connect"), {"role": "director", "external": "homepage"})
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Homepage Person")
		self.assertContains(response, 'href="https://example.com"')
		self.assertNotContains(response, "Homepage: https://example.com")

		response = self.client.get(reverse("connect"), {"role": "director", "external": "youtube"})
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'href="https://www.youtube.com/@JosephKosinski"')
		self.assertContains(response, "YouTube")
		self.assertContains(response, "@JosephKosinski")
		self.assertNotContains(response, "YouTube: @")

		response = self.client.get(reverse("connect"), {"role": "studio", "external": "instagram"})
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Studio People")
		self.assertContains(response, 'class="connect-studio-media"')
		self.assertContains(response, 'href="https://studio.example"')
		self.assertContains(response, "Homepage")
		self.assertContains(response, "https://studio.example")
		self.assertNotContains(response, 'width="300" height="450"')
		self.assertNotContains(response, "Homepage: ")
		self.assertNotContains(response, "Instagram")
		self.assertNotContains(response, "Facebook")
		self.assertNotContains(response, "YouTube")
		self.assertNotContains(response, "Wikidata")

		partial_response = self.client.get(reverse("connect"), {"role": "director", "external": "homepage", "partial": "1"})
		self.assertEqual(partial_response.status_code, 200)
		self.assertEqual(partial_response.json()["ok"], True)
		self.assertIn("connect-shell", partial_response.json()["html"])

	def test_home_menu_links_to_connect(self) -> None:
		response = self.client.get(reverse("home"))
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, reverse("connect"))


class DiaryPageTests(TestCase):
	def setUp(self) -> None:
		self.User = get_user_model()
		self.user = self.User.objects.create_user(username="diary-user", password="testpass123")
		self.client.force_login(self.user)

	def test_diary_page_renders_empty_connection_state(self) -> None:
		response = self.client.get(reverse("diary"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Diary")
		self.assertContains(response, "Letterboxd Username")
		self.assertContains(response, "Calendar View")
		self.assertContains(response, "List View")
		self.assertContains(response, "data-diary-sync-progress")

	def test_diary_settings_saves_username(self) -> None:
		response = self.client.post(reverse("diary_settings"), {"letterboxd_username": "@example_user"})

		self.assertEqual(response.status_code, 302)
		account = DiaryAccount.objects.get(user=self.user)
		self.assertEqual(account.letterboxd_username, "example_user")
		self.assertRedirects(response, reverse("diary"))

	def test_diary_import_upload_creates_entries(self) -> None:
		csv_content = (
			"Name,Year,Watched Date,Date,Rating,Liked,Rewatch,Review,URI\n"
			"Come and See,1985,2026-07-10,2026-07-11,5,yes,no,Great film,https://letterboxd.com/film/come-and-see/\n"
		)
		upload = SimpleUploadedFile("letterboxd.csv", csv_content.encode("utf-8"), content_type="text/csv")
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client
			response = self.client.post(reverse("diary_import_start"), {"import_file": upload})

			self.assertEqual(response.status_code, 200)
			payload = response.json()
			self.assertTrue(payload["ok"])
			progress_url = payload["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 1)
		entry = DiaryEntry.objects.get(user=self.user)
		self.assertEqual(entry.original_title, "Come and See")
		self.assertEqual(entry.original_release_year, 1985)
		self.assertEqual(entry.watched_date, date(2026, 7, 10))
		self.assertEqual(str(entry.rating), "5.0")
		self.assertTrue(entry.liked)
		self.assertFalse(entry.rewatch)
		self.assertEqual(entry.tmdb_id, 1)
		self.assertEqual(entry.match_source, DiaryEntry.MatchSource.AUTO)
		self.assertEqual(entry.official_title, "Come and See")

	def test_diary_sync_start_imports_rss_entries(self) -> None:
		rss_xml = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<rss version=\"2.0\">
  <channel>
    <title>Letterboxd Diary</title>
    <item>
      <title>Come and See</title>
      <guid>https://letterboxd.com/film/come-and-see/</guid>
      <pubDate>Fri, 11 Jul 2026 10:00:00 +0000</pubDate>
      <description><![CDATA[Great film]]></description>
      <memberRating>5</memberRating>
      <like>yes</like>
      <rewatch>no</rewatch>
      <year>1985</year>
    </item>
  </channel>
</rss>
"""
		self.client.post(reverse("diary_settings"), {"letterboxd_username": "@example_user"})
		with patch("catalog.views.diary.requests.get") as mock_get, patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_response = Mock()
			mock_response.text = rss_xml
			mock_response.raise_for_status.return_value = None
			mock_get.return_value = mock_response

			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client

			response = self.client.post(reverse("diary_sync_start"))
			self.assertEqual(response.status_code, 200)
			payload = response.json()
			self.assertTrue(payload["ok"])
			progress_url = payload["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 1)
		entry = DiaryEntry.objects.get(user=self.user)
		self.assertEqual(entry.original_title, "Come and See")
		self.assertEqual(entry.rss_guid, "https://letterboxd.com/film/come-and-see/")
		self.assertEqual(entry.tmdb_id, 1)
		account = DiaryAccount.objects.get(user=self.user)
		self.assertIsNotNone(account.last_successful_sync_at)

	def test_deleted_diary_entry_is_not_recreated_by_rss_sync(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rss_guid="https://letterboxd.com/film/come-and-see/",
			tmdb_id=1,
			official_title="Come and See",
			match_source=DiaryEntry.MatchSource.AUTO,
		)

		delete_response = self.client.post(
			reverse("diary_entry_delete", kwargs={"entry_id": entry.id}),
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
			HTTP_ACCEPT="application/json",
		)
		self.assertEqual(delete_response.status_code, 200)
		self.assertFalse(DiaryEntry.objects.filter(pk=entry.pk).exists())

		rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Come and See</title>
      <guid>https://letterboxd.com/film/come-and-see/</guid>
      <pubDate>Fri, 11 Jul 2026 10:00:00 +0000</pubDate>
      <year>1985</year>
    </item>
  </channel>
</rss>
"""
		self.client.post(reverse("diary_settings"), {"letterboxd_username": "@example_user"})
		with patch("catalog.views.diary.requests.get") as mock_get, patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_response = Mock()
			mock_response.text = rss_xml
			mock_response.raise_for_status.return_value = None
			mock_get.return_value = mock_response
			mock_tmdb.return_value = Mock()

			response = self.client.post(reverse("diary_sync_start"))
			self.assertEqual(response.status_code, 200)
			progress = None
			for _ in range(30):
				progress = self.client.get(response.json()["progress_url"]).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 0)
		mock_tmdb.assert_not_called()

	def test_diary_sync_prefers_letterboxd_watched_date_and_film_title(self) -> None:
		rss_xml = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<rss version=\"2.0\" xmlns:letterboxd=\"https://letterboxd.com/rss/1.0/\" xmlns:tmdb=\"https://themoviedb.org/rss/1.0/\" xmlns:dc=\"http://purl.org/dc/elements/1.1/\">
  <channel>
    <title>Letterboxd Diary</title>
    <item>
      <title>Obsession, 2025 - ★★★★★</title>
      <link>https://letterboxd.com/ceiletoiles/film/obsession-2025/</link>
      <guid isPermaLink=\"false\">letterboxd-watch-1375601173</guid>
      <pubDate>Wed, 1 Jul 2026 04:30:42 +1200</pubDate>
      <letterboxd:watchedDate>2026-06-30</letterboxd:watchedDate>
      <letterboxd:rewatch>No</letterboxd:rewatch>
      <letterboxd:filmTitle>Obsession</letterboxd:filmTitle>
      <letterboxd:filmYear>2025</letterboxd:filmYear>
      <letterboxd:memberRating>5.0</letterboxd:memberRating>
      <letterboxd:memberLike>Yes</letterboxd:memberLike>
      <tmdb:movieId>1339713</tmdb:movieId>
      <description><![CDATA[
        <p><img src=\"https://a.ltrbxd.com/resized/film-poster/1/2/3/4/4/7/2/1234472-obsession-2025-2-0-600-0-900-crop.jpg?v=cff6fc00b6\"/></p>
        <p>Watched on Tuesday June 30, 2026.</p>
      ]]></description>
      <dc:creator>shiv</dc:creator>
    </item>
  </channel>
</rss>
"""
		self.client.post(reverse("diary_settings"), {"letterboxd_username": "@example_user"})

		with patch("catalog.views.diary.requests.get") as mock_get, patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_response = Mock()
			mock_response.text = rss_xml
			mock_response.raise_for_status.return_value = None
			mock_get.return_value = mock_response

			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1339713, "title": "Obsession", "release_date": "2025-01-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client

			response = self.client.post(reverse("diary_sync_start"))
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		entry = DiaryEntry.objects.get(user=self.user)
		self.assertEqual(entry.original_title, "Obsession")
		self.assertEqual(entry.watched_date, date(2026, 6, 30))
		self.assertEqual(entry.rss_guid, "letterboxd-watch-1375601173")

	def test_diary_import_and_rss_sync_merge_same_film(self) -> None:
		csv_content = (
			"Name,Year,Date,Rating,Liked,Rewatch,Review,URI\n"
			"Come and See,1985,2026-07-11,5,yes,no,Great film,https://letterboxd.com/film/come-and-see/\n"
		)
		upload = SimpleUploadedFile("letterboxd.csv", csv_content.encode("utf-8"), content_type="text/csv")
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client
			response = self.client.post(reverse("diary_import_start"), {"import_file": upload})
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 1)

		rss_xml = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<rss version=\"2.0\">
  <channel>
    <title>Letterboxd Diary</title>
    <item>
      <title>come and see</title>
      <guid>https://letterboxd.com/film/come-and-see/</guid>
      <pubDate>Fri, 11 Jul 2026 10:00:00 +0000</pubDate>
      <description><![CDATA[Great film again]]></description>
      <memberRating>5</memberRating>
      <like>yes</like>
      <rewatch>no</rewatch>
      <year>1985</year>
    </item>
  </channel>
</rss>
"""
		self.client.post(reverse("diary_settings"), {"letterboxd_username": "@example_user"})
		with patch("catalog.views.diary.requests.get") as mock_get, patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_response = Mock()
			mock_response.text = rss_xml
			mock_response.raise_for_status.return_value = None
			mock_get.return_value = mock_response

			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client

			response = self.client.post(reverse("diary_sync_start"))
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 1)
		entry = DiaryEntry.objects.get(user=self.user)
		self.assertEqual(entry.original_title, "Come and See")
		self.assertEqual(entry.rss_guid, "https://letterboxd.com/film/come-and-see/")
		mock_client.search_movies.assert_not_called()

	def test_diary_import_reimports_skip_existing_entry(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rss_guid="https://letterboxd.com/film/come-and-see/",
			tmdb_id=22,
			official_title="Old Match",
			poster_path="/old.jpg",
			release_date=date(1985, 7, 1),
			match_source=DiaryEntry.MatchSource.AUTO,
			manual_lock=False,
		)

		csv_content = (
			"Name,Year,Watched Date,Date,Rating,Liked,Rewatch,Review,URI\n"
			"Come and See,1985,2026-07-11,2026-07-12,5,yes,no,Great film,https://letterboxd.com/film/come-and-see/\n"
		)
		upload = SimpleUploadedFile("letterboxd.csv", csv_content.encode("utf-8"), content_type="text/csv")
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client
			response = self.client.post(reverse("diary_import_start"), {"import_file": upload})
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		entry = DiaryEntry.objects.get(user=self.user, rss_guid="https://letterboxd.com/film/come-and-see/")
		self.assertEqual(entry.tmdb_id, 22)
		self.assertEqual(entry.official_title, "Old Match")
		self.assertEqual(entry.poster_path, "/old.jpg")
		self.assertFalse(entry.manual_lock)
		mock_client.search_movies.assert_not_called()

	def test_diary_import_likes_csv_marks_existing_entry_liked(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rss_guid="https://letterboxd.com/film/come-and-see/",
			tmdb_id=22,
			official_title="Come and See",
			release_date=date(1985, 7, 1),
			match_source=DiaryEntry.MatchSource.AUTO,
			manual_lock=False,
			liked=False,
		)

		csv_content = (
			"Name,Year,URI\n"
			"Come and See,1985,https://letterboxd.com/film/come-and-see/\n"
		)
		upload = SimpleUploadedFile("films.csv", csv_content.encode("utf-8"), content_type="text/csv")

		response = self.client.post(reverse("diary_import_start"), {"import_file": upload})
		self.assertEqual(response.status_code, 200)
		progress_url = response.json()["progress_url"]

		progress = None
		for _ in range(30):
			progress = self.client.get(progress_url).json()
			if progress.get("status") != "running":
				break
			time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		entry.refresh_from_db()
		self.assertTrue(entry.liked)
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 1)

	def test_diary_import_films_csv_does_not_create_new_diary_entries(self) -> None:
		csv_content = (
			"Name,Year,URI\n"
			"Come and See,1985,https://letterboxd.com/film/come-and-see/\n"
		)
		upload = SimpleUploadedFile("films.csv", csv_content.encode("utf-8"), content_type="text/csv")

		response = self.client.post(reverse("diary_import_start"), {"import_file": upload})
		self.assertEqual(response.status_code, 200)
		progress_url = response.json()["progress_url"]

		progress = None
		for _ in range(30):
			progress = self.client.get(progress_url).json()
			if progress.get("status") != "running":
				break
			time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 0)

	def test_diary_import_zip_merges_diary_and_likes_files(self) -> None:
		zip_buffer = io.BytesIO()
		with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
			archive.writestr(
				"diary.csv",
				(
					"Name,Year,Watched Date,Date,Rating,Liked,Rewatch,Review,URI\n"
					"Come and See,1985,2026-07-11,2026-07-12,5,no,no,Great film,https://letterboxd.com/film/come-and-see/\n"
				),
			)
			archive.writestr(
				"deleted/diary.csv",
				(
					"Name,Year,Watched Date,Date,Rating,Liked,Rewatch,Review,URI\n"
					"Bad Import,2000,2026-07-10,2026-07-10,1,no,no,Ignore me,https://example.com/\n"
				),
			)
			archive.writestr(
				"likes/films.csv",
				(
					"Name,Year,URI\n"
					"Come and See,1985,https://letterboxd.com/film/come-and-see/\n"
				),
			)
			archive.writestr(
				"watchlist.csv",
				(
					"Name,Year,Date\n"
					"Unrelated Film,2020,2026-07-11\n"
				),
			)
		zip_buffer.seek(0)
		upload = SimpleUploadedFile("letterboxd-export.zip", zip_buffer.read(), content_type="application/zip")

		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client
			response = self.client.post(reverse("diary_import_start"), {"import_file": upload})
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		entry = DiaryEntry.objects.get(user=self.user)
		self.assertEqual(entry.original_title, "Come and See")
		self.assertTrue(entry.liked)
		self.assertEqual(entry.tmdb_id, 1)
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 1)

	def test_diary_import_keeps_missing_entries_from_letterboxd_export(self) -> None:
		DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rss_guid="https://letterboxd.com/film/come-and-see/",
			tmdb_id=1,
			official_title="Come and See",
			poster_path="/poster.jpg",
			release_date=date(1985, 7, 1),
			match_source=DiaryEntry.MatchSource.AUTO,
			manual_lock=False,
		)
		stale = DiaryEntry.objects.create(
			user=self.user,
			original_title="Old Film",
			original_release_year=1980,
			watched_date=date(2026, 7, 1),
			rss_guid="https://letterboxd.com/film/old-film/",
			tmdb_id=9,
			official_title="Old Film",
			poster_path="/old.jpg",
			release_date=date(1980, 1, 1),
			match_source=DiaryEntry.MatchSource.AUTO,
			manual_lock=False,
		)

		csv_content = (
			"Name,Year,Watched Date,Date,Rating,Liked,Rewatch,Review,URI\n"
			"Come and See,1985,2026-07-11,2026-07-12,5,yes,no,Great film,https://letterboxd.com/film/come-and-see/\n"
		)
		upload = SimpleUploadedFile("letterboxd.csv", csv_content.encode("utf-8"), content_type="text/csv")
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client
			response = self.client.post(reverse("diary_import_start"), {"import_file": upload})
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertTrue(DiaryEntry.objects.filter(pk=stale.pk).exists())
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 2)
		mock_client.search_movies.assert_not_called()

	def test_diary_import_keeps_manual_match_on_reimport(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rss_guid="https://letterboxd.com/film/come-and-see/",
			tmdb_id=22,
			official_title="Correct Film",
			poster_path="/new.jpg",
			release_date=date(1985, 7, 1),
			match_source=DiaryEntry.MatchSource.MANUAL,
			manual_lock=True,
		)

		csv_content = (
			"Name,Year,Watched Date,Date,Rating,Liked,Rewatch,Review,URI\n"
			"Come and See,1985,2026-07-11,2026-07-12,5,yes,no,Great film,https://letterboxd.com/film/come-and-see/\n"
		)
		upload = SimpleUploadedFile("letterboxd.csv", csv_content.encode("utf-8"), content_type="text/csv")
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client
			response = self.client.post(reverse("diary_import_start"), {"import_file": upload})
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		entry.refresh_from_db()
		self.assertEqual(entry.tmdb_id, 22)
		self.assertEqual(entry.official_title, "Correct Film")
		self.assertEqual(entry.poster_path, "/new.jpg")
		self.assertTrue(entry.manual_lock)

	def test_diary_sync_start_forces_recent_sync(self) -> None:
		rss_xml = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<rss version=\"2.0\">
  <channel>
    <title>Letterboxd Diary</title>
    <item>
      <title>Come and See</title>
      <guid>https://letterboxd.com/film/come-and-see/</guid>
      <pubDate>Fri, 11 Jul 2026 10:00:00 +0000</pubDate>
      <description><![CDATA[Great film]]></description>
      <memberRating>5</memberRating>
      <like>yes</like>
      <rewatch>no</rewatch>
      <year>1985</year>
    </item>
  </channel>
</rss>
"""
		self.client.post(reverse("diary_settings"), {"letterboxd_username": "@example_user"})
		account = DiaryAccount.objects.get(user=self.user)
		account.last_successful_sync_at = timezone.now()
		account.save(update_fields=["last_successful_sync_at", "updated_at"])

		with patch("catalog.views.diary.requests.get") as mock_get, patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_response = Mock()
			mock_response.text = rss_xml
			mock_response.raise_for_status.return_value = None
			mock_get.return_value = mock_response

			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client

			response = self.client.post(reverse("diary_sync_start"))
			self.assertEqual(response.status_code, 200)
			payload = response.json()
			self.assertTrue(payload["ok"])

			progress = None
			for _ in range(30):
				progress = self.client.get(payload["progress_url"]).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 1)

	def test_diary_sync_preserves_missing_old_entries_from_letterboxd_feed(self) -> None:
		DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rss_guid="letterboxd-watch-1375601173",
			tmdb_id=1,
			official_title="Come and See",
			poster_path="/poster.jpg",
			release_date=date(1985, 7, 1),
			match_source=DiaryEntry.MatchSource.AUTO,
			manual_lock=False,
		)
		stale = DiaryEntry.objects.create(
			user=self.user,
			original_title="Old Film",
			original_release_year=1980,
			watched_date=date(2026, 6, 1),
			rss_guid="letterboxd-watch-old-1",
			tmdb_id=9,
			official_title="Old Film",
			poster_path="/old.jpg",
			release_date=date(1980, 1, 1),
			match_source=DiaryEntry.MatchSource.AUTO,
			manual_lock=False,
		)

		rss_xml = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<rss version=\"2.0\">
  <channel>
    <title>Letterboxd Diary</title>
    <item>
      <title>Come and See</title>
      <guid>letterboxd-watch-1375601173</guid>
      <pubDate>Fri, 11 Jul 2026 10:00:00 +0000</pubDate>
      <description><![CDATA[Great film]]></description>
      <memberRating>5</memberRating>
      <like>yes</like>
      <rewatch>no</rewatch>
      <year>1985</year>
    </item>
  </channel>
</rss>
"""
		self.client.post(reverse("diary_settings"), {"letterboxd_username": "@example_user"})

		with patch("catalog.views.diary.requests.get") as mock_get, patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_response = Mock()
			mock_response.text = rss_xml
			mock_response.raise_for_status.return_value = None
			mock_get.return_value = mock_response

			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 1, "title": "Come and See", "release_date": "1985-07-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client

			response = self.client.post(reverse("diary_sync_start"))
			self.assertEqual(response.status_code, 200)
			progress_url = response.json()["progress_url"]

			progress = None
			for _ in range(30):
				progress = self.client.get(progress_url).json()
				if progress.get("status") != "running":
					break
				time.sleep(0.1)

		self.assertIsNotNone(progress)
		self.assertEqual(progress.get("status"), "done")
		self.assertTrue(DiaryEntry.objects.filter(pk=stale.pk).exists())
		self.assertEqual(DiaryEntry.objects.filter(user=self.user).count(), 2)
		mock_client.search_movies.assert_not_called()

	def test_diary_movie_search_returns_matches(self) -> None:
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 10, "title": "Unknown Film", "release_date": "2024-01-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client

			response = self.client.get(reverse("diary_movie_search"), {"q": "Unknown Film 2024"})

		self.assertEqual(response.status_code, 200)
		payload = response.json()
		self.assertTrue(payload["ok"])
		self.assertGreaterEqual(len(payload["results"]), 1)
		self.assertEqual(payload["results"][0]["title"], "Unknown Film")

	def test_diary_movie_search_supports_tmdb_id_prefix(self) -> None:
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.get_movie.return_value = {
				"id": 1368337,
				"title": "Example Movie",
				"release_date": "2024-01-01",
				"poster_path": "/poster.jpg",
			}
			mock_tmdb.return_value = mock_client

			response = self.client.get(reverse("diary_movie_search"), {"q": "m:1368337"})

		self.assertEqual(response.status_code, 200)
		payload = response.json()
		self.assertTrue(payload["ok"])
		self.assertEqual(len(payload["results"]), 1)
		self.assertEqual(payload["results"][0]["tmdb_id"], 1368337)
		mock_client.get_movie.assert_called_once_with(1368337)
		mock_client.search_movies.assert_not_called()

	def test_diary_movie_search_treats_numeric_titles_as_titles(self) -> None:
		with patch("catalog.views.diary.TMDbClient.from_settings") as mock_tmdb:
			mock_client = Mock()
			mock_client.search_movies.return_value = {
				"results": [
					{"id": 7, "title": "123456", "release_date": "2024-01-01", "poster_path": "/poster.jpg"},
				]
			}
			mock_tmdb.return_value = mock_client

			response = self.client.get(reverse("diary_movie_search"), {"q": "123456"})

		self.assertEqual(response.status_code, 200)
		payload = response.json()
		self.assertTrue(payload["ok"])
		self.assertGreaterEqual(len(payload["results"]), 1)
		self.assertEqual(payload["results"][0]["title"], "123456")
		mock_client.get_movie.assert_not_called()
		mock_client.search_movies.assert_called_once()

	def test_diary_entry_update_replaces_movie(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Unknown Film",
			original_release_year=2024,
			watched_date=date(2026, 7, 11),
			tmdb_id=10,
			official_title="Unknown Film",
			poster_path="/old.jpg",
			release_date=date(2024, 1, 1),
		)

		with patch("catalog.views.diary.get_or_sync_movie") as mock_movie:
			mock_movie.return_value = Mock(
				tmdb_id=22,
				title="Correct Film",
				poster_path="/new.jpg",
				release_date=date(2024, 2, 1),
			)
			response = self.client.post(
				reverse("diary_entry_update", kwargs={"entry_id": entry.id}),
				{
					"tmdb_id": "22",
					"rating": "4.5",
					"liked": "on",
					"rewatch": "",
					"review": "Great film",
				},
			)

		self.assertEqual(response.status_code, 302)
		entry.refresh_from_db()
		self.assertEqual(entry.tmdb_id, 22)
		self.assertEqual(entry.official_title, "Correct Film")
		self.assertEqual(entry.poster_path, "/new.jpg")
		self.assertTrue(entry.manual_lock)
		self.assertEqual(str(entry.rating), "4.5")
		self.assertTrue(entry.liked)
		self.assertFalse(entry.rewatch)
		self.assertEqual(entry.review, "Great film")

	def test_diary_calendar_page_renders(self) -> None:
		DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rating=Decimal("5.0"),
			liked=True,
			official_title="Come and See",
		)

		response = self.client.get(reverse("diary_calendar"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Diary Calendar")
		self.assertContains(response, "Come and See")
		self.assertContains(response, "July 2026")

	def test_diary_calendar_page_includes_entries_beyond_120th(self) -> None:
		for idx in range(121):
			DiaryEntry.objects.create(
				user=self.user,
				original_title=f"Film {idx:03d}",
				original_release_year=1985,
				watched_date=date(2026, 7, 11),
			)

		response = self.client.get(reverse("diary_calendar"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Film 120")

	def test_diary_list_page_renders(self) -> None:
		DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			rating=Decimal("5.0"),
			liked=True,
			official_title="Come and See",
		)

		response = self.client.get(reverse("diary_list"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Diary List")
		self.assertContains(response, "Come and See")
		self.assertContains(response, "diary-rating-stars")

	def test_diary_entry_update_saves_changes(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
		)

		response = self.client.post(
			reverse("diary_entry_update", kwargs={"entry_id": entry.id}),
			{
				"rating": "4.5",
				"liked": "on",
				"rewatch": "",
				"review": "Great film",
			},
		)

		self.assertEqual(response.status_code, 302)
		entry.refresh_from_db()
		self.assertEqual(str(entry.rating), "4.5")
		self.assertTrue(entry.liked)
		self.assertFalse(entry.rewatch)
		self.assertEqual(entry.review, "Great film")

	def test_diary_entry_update_returns_to_current_view(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
		)

		response = self.client.post(
			reverse("diary_entry_update", kwargs={"entry_id": entry.id}),
			{
				"rating": "4.5",
				"liked": "on",
				"rewatch": "",
				"review": "Great film",
				"return_to": reverse("diary_calendar"),
			},
		)

		self.assertEqual(response.status_code, 302)
		self.assertEqual(response.url, reverse("diary_calendar"))

	def test_diary_entry_update_returns_json_for_ajax(self) -> None:
		entry = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
		)

		response = self.client.post(
			reverse("diary_entry_update", kwargs={"entry_id": entry.id}),
			{
				"rating": "4.5",
				"liked": "on",
				"rewatch": "",
				"review": "Great film",
				"return_to": reverse("diary_calendar"),
			},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
			HTTP_ACCEPT="application/json",
		)

		self.assertEqual(response.status_code, 200)
		payload = response.json()
		self.assertTrue(payload["ok"])
		self.assertEqual(payload["entry"]["review"], "Great film")
		self.assertTrue(payload["entry"]["liked"])

	def test_diary_entry_update_allows_same_tmdb_for_rewatch_entries(self) -> None:
		DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 11),
			tmdb_id=1,
			official_title="Come and See",
			release_date=date(1985, 7, 1),
			manual_lock=True,
		)
		second = DiaryEntry.objects.create(
			user=self.user,
			original_title="Come and See",
			original_release_year=1985,
			watched_date=date(2026, 7, 12),
		)

		with patch("catalog.views.diary.get_or_sync_movie") as mock_movie:
			mock_movie.return_value = Mock(
				tmdb_id=1,
				title="Come and See",
				poster_path="/poster.jpg",
				release_date=date(1985, 7, 1),
			)
			response = self.client.post(
				reverse("diary_entry_update", kwargs={"entry_id": second.id}),
				{
					"tmdb_id": "1",
					"rating": "4.5",
					"liked": "on",
					"rewatch": "on",
					"review": "Second watch",
				},
			)

		self.assertEqual(response.status_code, 302)
		second.refresh_from_db()
		self.assertEqual(second.tmdb_id, 1)
		self.assertEqual(second.official_title, "Come and See")
		self.assertTrue(second.manual_lock)
		self.assertTrue(second.rewatch)
		self.assertTrue(second.liked)
		self.assertEqual(second.review, "Second watch")


class PersonComebackHelperTests(TestCase):
	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_get_person_last_release_date_ignores_future_titles(self) -> None:
		credits = {
			"cast": [
				{"id": 1, "release_date": "2016-01-01", "media_type": "movie"},
				{"id": 2, "release_date": "2030-01-01", "media_type": "movie"},
			],
			"crew": [
				{"id": 3, "release_date": "2018-05-01", "media_type": "movie"},
			],
		}

		self.assertEqual(get_person_last_release_date(credits), date(2018, 5, 1))

	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_get_person_first_release_date_ignores_future_titles(self) -> None:
		credits = {
			"cast": [
				{"id": 1, "release_date": "2016-01-01", "media_type": "movie"},
				{"id": 2, "release_date": "2030-01-01", "media_type": "movie"},
			],
			"crew": [
				{"id": 3, "release_date": "2018-05-01", "media_type": "movie"},
			],
		}

		self.assertEqual(get_person_first_release_date(credits), date(2016, 1, 1))

	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_get_person_comeback_info_flags_long_gap(self) -> None:
		credits = {
			"cast": [
				{"id": 1, "release_date": "2010-01-01", "media_type": "movie"},
			],
		}

		info = get_person_comeback_info(credits)
		self.assertIsNotNone(info)
		assert info is not None
		self.assertEqual(info["last_release_date"], date(2010, 1, 1))
		self.assertGreaterEqual(int(info["gap_days"]), 365 * 3)
		self.assertIn("year", str(info["gap_label"]))

	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_get_person_comeback_info_is_followed_role_specific(self) -> None:
		credits = {
			"cast": [
				{"id": 1, "release_date": "2025-01-01", "media_type": "movie", "character": "Lead"},
			],
			"crew": [
				{"id": 2, "release_date": "2010-01-01", "media_type": "movie", "job": "Director"},
			],
		}

		actor_info = get_person_comeback_info(credits, followed_role="Actor")
		director_info = get_person_comeback_info(credits, followed_role="Director")

		self.assertIsNone(actor_info)
		self.assertIsNotNone(director_info)

	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_get_person_comeback_info_excludes_passive_and_self_credits(self) -> None:
		credits = {
			"cast": [
				{"id": 1, "release_date": "2012-01-01", "media_type": "movie", "character": "Hero"},
				{"id": 2, "release_date": "2025-01-01", "media_type": "movie", "character": "Self"},
			],
			"crew": [
				{"id": 3, "release_date": "2012-01-01", "media_type": "movie", "job": "Writer"},
				{"id": 4, "release_date": "2025-01-01", "media_type": "movie", "job": "Original Screenplay"},
			],
		}

		actor_info = get_person_comeback_info(credits, followed_role="Actor")
		writer_info = get_person_comeback_info(credits, followed_role="Writer")

		self.assertIsNotNone(actor_info)
		self.assertIsNotNone(writer_info)
		assert actor_info is not None
		assert writer_info is not None
		self.assertEqual(actor_info["last_release_date"], date(2012, 1, 1))
		self.assertEqual(writer_info["last_release_date"], date(2012, 1, 1))

	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_get_person_active_info_is_followed_role_specific(self) -> None:
		credits = {
			"cast": [
				{"id": 1, "release_date": "2010-01-01", "media_type": "movie", "character": "Lead"},
			],
			"crew": [
				{"id": 2, "release_date": "2020-01-01", "media_type": "movie", "job": "Director"},
			],
		}

		actor_info = get_person_active_info(credits, followed_role="Actor")
		director_info = get_person_active_info(credits, followed_role="Director")

		self.assertIsNotNone(actor_info)
		self.assertIsNotNone(director_info)
		assert actor_info is not None
		assert director_info is not None
		self.assertEqual(actor_info["first_release_date"], date(2010, 1, 1))
		self.assertEqual(director_info["first_release_date"], date(2020, 1, 1))

	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_build_person_comeback_event_meta_returns_meta_for_returning_movie(self) -> None:
		meta = build_person_comeback_event_meta(
			old_release_dates={1: "2014-01-01"},
			new_release_dates={99: "2021-01-01"},
			new_movie_ids={99},
		)

		self.assertIn(99, meta)
		self.assertEqual(meta[99]["kind"], "comeback")
		self.assertEqual(meta[99]["last_release_date"], "2014-01-01")
		self.assertEqual(meta[99]["new_release_date"], "2021-01-01")


class NewMovieArrivalMetadataTests(TestCase):
	@override_settings(TMDB_PERSON_COMEBACK_GAP_YEARS=3)
	def test_record_new_movie_arrivals_persists_comeback_metadata(self) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="gap-user", password="pw")
		future_release_date = timezone.now().date() + timedelta(days=30)
		movie = Movie.objects.create(tmdb_id=12345, title="Comeback Film", release_date=future_release_date)

		created = record_new_movie_arrivals(
			user=user,
			source_type="person",
			source_id=77,
			source_name="Example Person",
			old_movie_ids=set(),
			new_movie_ids={movie.tmdb_id},
			role="actor",
			old_release_dates={1: "2014-01-01"},
			new_release_dates={movie.tmdb_id: future_release_date.isoformat()},
			new_event_meta_by_movie={
				movie.tmdb_id: {
					"kind": "comeback",
					"last_release_date": "2014-01-01",
					"new_release_date": future_release_date.isoformat(),
					"gap_days": 2557,
					"gap_label": "7 years",
					"threshold_days": 1095,
				},
			},
		)

		self.assertEqual(created, 1)
		arrival = NewMovieArrival.objects.get(user=user, movie=movie, event_type="new")
		self.assertEqual(arrival.event_meta.get("kind"), "comeback")
		self.assertEqual(arrival.event_meta.get("gap_label"), "7 years")

	def test_record_new_movie_arrivals_skips_past_released_movies(self) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="past-user", password="pw")
		movie = Movie.objects.create(tmdb_id=55555, title="Old Film", release_date=date(2022, 10, 10))

		created = record_new_movie_arrivals(
			user=user,
			source_type="person",
			source_id=9,
			source_name="Example Person",
			old_movie_ids=set(),
			new_movie_ids={movie.tmdb_id},
			role="actor",
		)

		self.assertEqual(created, 0)
		self.assertFalse(NewMovieArrival.objects.filter(user=user, movie=movie).exists())

	def test_record_new_movie_arrivals_skips_past_release_date_updates(self) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="past-update-user", password="pw")
		movie = Movie.objects.create(tmdb_id=55556, title="Old Film 2", release_date=date(2022, 10, 10))

		created = record_new_movie_arrivals(
			user=user,
			source_type="person",
			source_id=9,
			source_name="Example Person",
			old_movie_ids={movie.tmdb_id},
			new_movie_ids={movie.tmdb_id},
			role="actor",
			old_release_dates={movie.tmdb_id: "2022-10-08"},
			new_release_dates={movie.tmdb_id: "2022-10-10"},
		)

		self.assertEqual(created, 0)
		self.assertFalse(NewMovieArrival.objects.filter(user=user, movie=movie).exists())


class MovieCrewGroupingTests(TestCase):
	def test_build_crew_groups_places_music_jobs_after_cinematography(self) -> None:
		groups = _build_crew_groups(
			{
				"crew": [
					{"id": 1, "name": "Writer One", "job": "Writer"},
					{"id": 2, "name": "DoP One", "job": "Director of Photography"},
					{"id": 3, "name": "Composer One", "job": "Original Music Composer"},
					{"id": 4, "name": "Theme One", "job": "Theme Music Composer"},
					{"id": 5, "name": "Score One", "job": "Music"},
					{"id": 6, "name": "Song One", "job": "Songs"},
					{"id": 7, "name": "Playback One", "job": "Playback Singer"},
					{"id": 8, "name": "Voice One", "job": "Vocals"},
				],
			}
		)

		self.assertEqual([group["job"] for group in groups], ["WRITER", "CINEMATOGRAPHY", "ORIGINAL MUSIC COMPOSER"])
		self.assertEqual(groups[2]["people"][0]["name"], "Composer One")
		self.assertEqual(
			[person["name"] for person in groups[2]["people"]],
			["Composer One", "Theme One", "Score One", "Song One", "Playback One", "Voice One"],
		)


class NewsletterIngestionTests(TestCase):
	def test_split_newsletter_items_strips_header_and_more_suffix(self) -> None:
		raw_text = """
Film Development

Oscar Isaac is set to star in a new Netflix Las Vegas drama. (more)

Scarlett Johansson is starring in Ari Aster's next A24 film, Scapegoat. (more)
""".strip()

		items = split_newsletter_items(raw_text)

		self.assertEqual(len(items), 2)
		self.assertFalse(items[0].lower().endswith("(more)"))
		self.assertIn("Oscar Isaac", items[0])
		self.assertIn("Scarlett Johansson", items[1])

	def test_upsert_parse_publish_and_unread_seen_flow(self) -> None:
		user = get_user_model().objects.create_user(username="newsletter-user", password="pw")
		rf = RequestFactory()

		raw_text = """
Film Development

Brendan Fraser is going to star in the Mars survival thriller Starman. (more)

Liam Hemsworth is set to star in They Like the Dark. (more)
""".strip()
		issue_date = date(2026, 5, 8)
		issue, created = upsert_issue_from_raw_text(
			provider_name="The Dailies",
			issue_date=issue_date,
			raw_text=raw_text,
			subject="Film Development",
		)
		self.assertTrue(created)

		items_count = parse_issue(issue)
		self.assertEqual(items_count, 2)
		self.assertTrue(publish_issue(issue))
		self.assertFalse(publish_issue(issue))

		issue2, created2 = upsert_issue_from_raw_text(
			provider_name="The Dailies",
			issue_date=issue_date,
			raw_text=raw_text,
			subject="Film Development",
		)
		self.assertFalse(created2)
		self.assertEqual(issue.id, issue2.id)

		request = rf.get("/")
		request.user = user
		context = new_arrivals_context(request)
		self.assertEqual(context["newsletter_new_arrivals_count"], 2)
		self.assertEqual(context["new_arrivals_count"], 2)

		first_item = NewsletterItem.objects.filter(issue=issue).order_by("position").first()
		assert first_item is not None
		NewsletterItemSeen.objects.create(user=user, item=first_item)

		context2 = new_arrivals_context(request)
		self.assertEqual(context2["newsletter_new_arrivals_count"], 1)
		self.assertEqual(context2["new_arrivals_count"], 1)
		self.assertEqual(NewsletterIssue.objects.count(), 1)


class MovieReleaseCountryLookupTests(TestCase):
	def test_release_groups_use_tmdb_country_lookup(self) -> None:
		country_lookup = _build_country_name_lookup(
			[
				{"iso_3166_1": "AX", "english_name": "Aland Islands"},
			]
		)
		release_groups = _build_release_groups(
			{
				"release_dates": {
					"results": [
						{
							"iso_3166_1": "AX",
							"release_dates": [
								{
									"release_date": "2024-01-01T00:00:00.000Z",
									"type": 3,
									"certification": "PG",
									"note": "Festival premiere",
								},
							],
						}
					]
				}
			},
			country_lookup,
		)

		self.assertEqual(release_groups[0]["releases"][0]["country_name"], "Aland Islands")


class NewArrivalsSeenHistoryTests(TestCase):
	def test_new_arrivals_visit_sets_seen_at_for_movie_and_newsletter(self) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="history-user", password="pw")
		future_release_date = timezone.now().date() + timedelta(days=1)
		movie = Movie.objects.create(tmdb_id=501, title="History Movie", release_date=future_release_date)

		arrival = NewMovieArrival.objects.create(
			user=user,
			movie=movie,
			event_type="new",
			source_type="person",
			source_id=99,
			source_name="Example Person",
			role="director",
			is_seen=False,
		)

		issue = NewsletterIssue.objects.create(
			provider_name="The Dailies",
			issue_date=date(2026, 5, 8),
			subject="Issue",
			raw_text="Sample",
			source_hash="histtesthash01",
			status=NewsletterIssue.STATUS_PUBLISHED,
		)
		item = NewsletterItem.objects.create(
			issue=issue,
			position=1,
			text="Sample item",
			normalized_text="histnormhash01",
		)

		client = self.client
		client.force_login(user)
		response = client.get(reverse("new_arrivals"))
		self.assertEqual(response.status_code, 200)

		arrival.refresh_from_db()
		self.assertTrue(arrival.is_seen)
		self.assertIsNotNone(arrival.seen_at)

		seen = NewsletterItemSeen.objects.filter(user=user, item=item).first()
		self.assertIsNotNone(seen)
		assert seen is not None
		self.assertIsNotNone(seen.seen_at)

	def test_new_arrivals_context_ignores_past_movie_rows(self) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="count-user", password="pw")
		future_release_date = timezone.now().date() + timedelta(days=1)
		future_movie = Movie.objects.create(tmdb_id=601, title="Future Movie", release_date=future_release_date)
		past_movie = Movie.objects.create(tmdb_id=602, title="Past Movie", release_date=date(2022, 10, 10))

		NewMovieArrival.objects.create(
			user=user,
			movie=future_movie,
			event_type="new",
			source_type="person",
			source_id=99,
			source_name="Example Person",
			role="director",
			is_seen=False,
		)
		NewMovieArrival.objects.create(
			user=user,
			movie=past_movie,
			event_type="new",
			source_type="person",
			source_id=100,
			source_name="Old Person",
			role="actor",
			is_seen=False,
		)

		rf = RequestFactory()
		request = rf.get("/")
		request.user = user
		context = new_arrivals_context(request)

		self.assertEqual(context["movie_new_arrivals_count"], 1)
		self.assertEqual(context["new_arrivals_count"], 1)


class SearchPrefixTests(TestCase):
	def setUp(self) -> None:
		self.User = get_user_model()
		self.viewer = self.User.objects.create_user(username="viewer", password="pw")
		self.target = self.User.objects.create_user(username="alice", password="pw")

	@patch("catalog.views.search.TMDbClient.from_settings")
	def test_user_prefixed_search_uses_local_users_only(self, mock_tmdb) -> None:
		mock_tmdb.side_effect = AssertionError("TMDb should not be used for user-prefixed search")

		client = self.client
		client.force_login(self.viewer)
		response = client.get(reverse("search"), {"q": "u:@alice"})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["user_results"], [{"username": "alice"}])
		self.assertEqual(response.context["people_results"], [])
		self.assertEqual(response.context["company_results"], [])
		self.assertEqual(response.context["movie_results"], [])
		mock_tmdb.assert_not_called()

	@patch("catalog.views.search.TMDbClient.from_settings")
	def test_user_prefixed_search_suggest_skips_tmdb(self, mock_tmdb) -> None:
		mock_tmdb.side_effect = AssertionError("TMDb should not be used for user-prefixed suggestions")

		client = self.client
		client.force_login(self.viewer)
		response = client.get(reverse("search_suggest"), {"q": "u:@alice"})

		self.assertEqual(response.status_code, 200)
		data = response.json()
		self.assertEqual(data["people"], [])
		self.assertEqual(data["companies"], [])
		self.assertEqual(data["movies"], [])
		mock_tmdb.assert_not_called()


class RelatedLinksTests(TestCase):
	def test_person_detail_exposes_related_links(self) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="related-user", password="pw")
		person = Person.objects.create(
			tmdb_id=99,
			name="Example Person",
			profile_path="/profile.jpg",
			tmdb_raw={
				"name": "Example Person",
				"homepage": "https://example.com",
				"imdb_id": "nm1234567",
				"external_ids": {"instagram_id": "example"},
			},
			tmdb_credits_raw={"cast": []},
			tmdb_last_sync_at=timezone.now(),
		)
		PersonFollow.objects.create(user=user, person=person, name=person.name, role="Actor")

		with patch("catalog.views.person.get_or_sync_person", return_value=person):
			client = self.client
			client.force_login(user)
			response = client.get(reverse("person_detail", args=[person.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		self.assertIn("related_links", response.context)
		self.assertTrue(any(link["label"] == "TMDb" for link in response.context["related_links"]))

	@patch("catalog.views.person.TMDbClient.from_settings")
	@patch("catalog.views.person.get_or_sync_person")
	def test_person_detail_sorts_filmography_by_popularity_for_followed_person(
		self,
		mock_get_or_sync_person,
		mock_tmdb_from_settings,
	) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="followed-sort-user", password="pw")
		person = Person.objects.create(
			tmdb_id=104,
			name="Followed Sort Person",
			profile_path="/profile.jpg",
			tmdb_raw={"name": "Followed Sort Person", "external_ids": {}},
			tmdb_credits_raw={
				"cast": [
					{
						"id": 401,
						"title": "Low Popularity",
						"character": "Lead",
						"media_type": "movie",
						"poster_path": "/low.jpg",
						"release_date": "2025-01-01",
						"popularity": 2.0,
					},
					{
						"id": 402,
						"title": "High Popularity",
						"character": "Lead",
						"media_type": "movie",
						"poster_path": "/high.jpg",
						"release_date": "2010-01-01",
						"popularity": 90.0,
					},
				],
				"crew": [],
			},
			tmdb_last_sync_at=timezone.now(),
		)
		PersonFollow.objects.create(user=user, person=person, name=person.name, role="Actor")
		mock_get_or_sync_person.return_value = person
		mock_client = Mock()
		mock_client.get_person_credits.return_value = person.tmdb_credits_raw
		mock_client.get_person_external_ids.return_value = {}
		mock_tmdb_from_settings.return_value = mock_client

		client = self.client
		client.force_login(user)
		response = client.get(reverse("person_detail", args=[person.tmdb_id]), {"filmography_sort": "popularity"})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			[it["title"] for it in response.context["filmography_items"][:2]],
			["High Popularity", "Low Popularity"],
		)
		self.assertContains(response, "Sort normally")

	@patch("catalog.views.person.TMDbClient.from_settings")
	def test_person_detail_sorts_filmography_by_popularity_for_non_followed_person(
		self,
		mock_tmdb_from_settings,
	) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="unfollowed-sort-user", password="pw")
		mock_client = Mock()
		mock_client.get_person.return_value = {
			"name": "Unfollowed Sort Person",
			"profile_path": "/profile.jpg",
			"external_ids": {},
		}
		mock_client.get_person_credits.return_value = {
			"cast": [
				{
					"id": 501,
					"title": "Fallback Popularity",
					"character": "Lead",
					"media_type": "movie",
					"poster_path": "/fallback.jpg",
					"release_date": "2023-01-01",
					"vote_average": 8.8,
					"vote_count": 1200,
				},
				{
					"id": 502,
					"title": "Low Popularity",
					"character": "Lead",
					"media_type": "movie",
					"poster_path": "/low.jpg",
					"release_date": "2024-01-01",
					"popularity": 1.0,
					"vote_average": 1.0,
					"vote_count": 1,
				},
			],
			"crew": [],
		}
		mock_client.get_person_external_ids.return_value = {}
		mock_tmdb_from_settings.return_value = mock_client

		client = self.client
		client.force_login(user)
		response = client.get(reverse("person_detail", args=[105]), {"filmography_sort": "popularity"})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			[it["title"] for it in response.context["filmography_items"][:2]],
			["Fallback Popularity", "Low Popularity"],
		)
		self.assertContains(response, "Sort normally")

	@patch("catalog.views.person.TMDbClient.from_settings")
	def test_person_detail_can_toggle_documentaries(self, mock_tmdb_from_settings) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="documentary-user", password="pw")
		mock_client = Mock()
		mock_client.get_person.return_value = {
			"name": "Documentary Person",
			"profile_path": "/profile.jpg",
			"external_ids": {},
		}
		mock_client.get_person_credits.return_value = {
			"cast": [
				{
					"id": 601,
					"title": "Documentary Film",
					"character": "Narrator",
					"media_type": "movie",
					"genre_ids": [99],
					"release_date": "2024-01-01",
				},
				{
					"id": 602,
					"title": "Feature Film",
					"character": "Lead",
					"media_type": "movie",
					"release_date": "2025-01-01",
				},
			],
			"crew": [],
		}
		mock_client.get_person_external_ids.return_value = {}
		mock_tmdb_from_settings.return_value = mock_client

		client = self.client
		client.force_login(user)
		url = reverse("person_detail", args=[106])

		response = client.get(url)
		self.assertEqual(response.status_code, 200)
		self.assertEqual([item["title"] for item in response.context["filmography_items"]], ["Feature Film"])
		self.assertContains(response, "Show documentaries")

		response = client.post(reverse("person_toggle_documentaries", args=[106]))
		self.assertRedirects(response, url)

		response = client.get(url)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			{item["title"] for item in response.context["filmography_items"]},
			{"Documentary Film", "Feature Film"},
		)
		self.assertContains(response, "Hide documentaries")

	def test_build_movie_related_links_includes_letterboxd_premiere_search(self) -> None:
		raw = {
			"title": "Obsession",
			"release_date": "2026-01-23",
			"release_dates": {
				"results": [
					{
						"iso_3166_1": "CA",
						"release_dates": [
							{
								"release_date": "2025-09-06T00:00:00.000Z",
								"type": 1,
								"note": "TIFF premiere",
							},
							{
								"release_date": "2026-01-23T00:00:00.000Z",
								"type": 3,
								"note": "Theatrical release",
							},
						],
					}
				]
			},
		}

		links = build_movie_related_links(1339713, raw)
		letterboxd = next(link for link in links if link["label"] == "Letterboxd")
		self.assertEqual(
			letterboxd["url"],
			"https://letterboxd.com/search/films/Obsession%202025/",
		)

	def test_build_movie_related_links_falls_back_to_earliest_release_date(self) -> None:
		raw = {
			"title": "Obsession",
			"release_date": "2026-01-23",
			"release_dates": {
				"results": [
					{
						"iso_3166_1": "US",
						"release_dates": [
							{
								"release_date": "2026-01-23T00:00:00.000Z",
								"type": 3,
							}
						],
					}
				]
			},
		}

		links = build_movie_related_links(1339713, raw)
		letterboxd = next(link for link in links if link["label"] == "Letterboxd")
		self.assertEqual(
			letterboxd["url"],
			"https://letterboxd.com/search/films/Obsession%202026/",
		)

	def test_build_movie_related_links_falls_back_to_movie_release_year(self) -> None:
		raw = {
			"title": "Obsession",
			"release_date": "2026-01-23",
		}

		links = build_movie_related_links(1339713, raw)
		letterboxd = next(link for link in links if link["label"] == "Letterboxd")
		self.assertEqual(
			letterboxd["url"],
			"https://letterboxd.com/search/films/Obsession%202026/",
		)

	@patch("catalog.views.person.get_person_status_label", return_value="Upcoming")
	@patch("catalog.views.person.TMDbClient.from_settings")
	@patch("catalog.views.person.get_or_sync_person")
	def test_person_detail_shows_status_beside_followed_role(
		self,
		mock_get_person,
		mock_tmdb_from_settings,
		_mock_status_label,
	) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="status-user", password="pw")
		person = Person.objects.create(
			tmdb_id=100,
			name="Status Person",
			profile_path="/profile.jpg",
			tmdb_raw={"name": "Status Person"},
			tmdb_credits_raw={"cast": []},
			tmdb_last_sync_at=timezone.now(),
		)
		PersonFollow.objects.create(user=user, person=person, name=person.name, role="Actor")
		mock_get_person.return_value = person
		mock_client = Mock()
		mock_client.get_person_credits.return_value = {
			"cast": [
				{
					"id": 401,
					"title": "Status Film",
					"character": "Lead",
					"media_type": "movie",
					"poster_path": "/status-film.jpg",
					"release_date": "2024-01-01",
					"popularity": 1.0,
				}
			],
			"crew": [],
		}
		mock_client.get_person_external_ids.return_value = {}
		mock_tmdb_from_settings.return_value = mock_client

		client = self.client
		client.force_login(user)
		response = client.get(reverse("person_detail", args=[person.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		self.assertContains(
			response,
			'<span class="person-role-name">Actor</span>',
			html=True,
		)
		self.assertContains(
			response,
			'<span class="person-role-status muted">| Upcoming</span>',
			html=True,
		)
		self.assertContains(response, "Watched: 0/1")

	@patch("catalog.views.person.TMDbClient.from_settings")
	@patch("catalog.views.person.get_or_sync_person")
	def test_person_detail_counts_watched_crew_roles_by_department(self, mock_get_person, mock_tmdb_from_settings) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="crew-watch-user", password="pw")
		crew_roles = [
			("Original Music Composer", 402, "Sound"),
			("Casting", 403, "Production"),
			("Editor", 404, "Editing"),
			("Graphic Designer", 405, "Art"),
		]
		person = Person.objects.create(
			tmdb_id=104,
			name="Crew Watch Person",
			profile_path="/profile.jpg",
			tmdb_raw={"name": "Crew Watch Person", "external_ids": {}},
			tmdb_credits_raw={
				"cast": [],
				"crew": [
					{
						"id": movie_id,
						"title": role,
						"job": role,
						"department": dept,
						"media_type": "movie",
						"poster_path": f"/{movie_id}.jpg",
						"release_date": "2024-01-01",
						"popularity": 1.0,
					}
					for role, movie_id, dept in crew_roles
				],
			},
			tmdb_last_sync_at=timezone.now(),
		)
		for role, movie_id, _dept in crew_roles:
			PersonFollow.objects.create(user=user, person=person, name=person.name, role=role)
			DiaryEntry.objects.create(
				user=user,
				original_title=role,
				original_release_year=2024,
				watched_date=date(2024, 1, 1),
				tmdb_id=movie_id,
				official_title=role,
				release_date=date(2024, 1, 1),
			)
		mock_get_person.return_value = person
		mock_client = Mock()
		mock_client.get_person_credits.return_value = person.tmdb_credits_raw
		mock_client.get_person_external_ids.return_value = {}
		mock_tmdb_from_settings.return_value = mock_client

		client = self.client
		client.force_login(user)
		response = client.get(reverse("person_detail", args=[person.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		statuses = {
			item["role"]: (item["watched_count"], item["total_count"])
			for item in response.context["follow_role_statuses"]
		}
		self.assertEqual(statuses["Original Music Composer"], (1, 1))
		self.assertEqual(statuses["Casting"], (1, 1))
		self.assertEqual(statuses["Editor"], (1, 1))
		self.assertEqual(statuses["Graphic Designer"], (1, 1))
		self.assertContains(response, "Watched: 1/1")

	@patch("catalog.models.build_movie_accent_color", return_value="#123456")
	@patch("catalog.views.person.TMDbClient.from_settings")
	@patch("catalog.views.person.get_or_sync_person")
	def test_person_detail_marks_watched_movies_from_diary(
		self,
		mock_get_person,
		mock_tmdb_from_settings,
		mock_build_accent,
	) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="watched-user", password="pw")
		person = Person.objects.create(
			tmdb_id=101,
			name="Watched Person",
			profile_path="/profile.jpg",
			tmdb_raw={"name": "Watched Person", "external_ids": {}},
			tmdb_credits_raw={
				"cast": [
					{
						"id": 202,
						"title": "Example Film",
						"character": "Lead",
						"media_type": "movie",
						"poster_path": "/tmdb-poster.jpg",
						"release_date": "2024-01-01",
						"popularity": 1.0,
					}
				],
				"crew": [],
			},
			tmdb_last_sync_at=timezone.now(),
		)
		PersonFollow.objects.create(user=user, person=person, name=person.name, role="Actor")
		DiaryEntry.objects.create(
			user=user,
			original_title="Older Title",
			original_release_year=2024,
			watched_date=date(2024, 1, 15),
			rating=Decimal("2.0"),
			tmdb_id=202,
			official_title="Example Film",
			poster_path="/older-diary-poster.jpg",
			release_date=date(2024, 1, 1),
		)
		entry = DiaryEntry.objects.create(
			user=user,
			original_title="Alternate Title",
			original_release_year=2024,
			watched_date=date(2024, 2, 1),
			rating=Decimal("5.0"),
			liked=True,
			rewatch=True,
			tmdb_id=202,
			official_title="Example Film",
			poster_path="/diary-poster.jpg",
			release_date=date(2024, 1, 1),
		)
		mock_get_person.return_value = person
		mock_client = Mock()
		mock_client.get_person_credits.return_value = {
			"cast": [
				{
					"id": 202,
					"title": "Example Film",
					"character": "Lead",
					"media_type": "movie",
					"poster_path": "/tmdb-poster.jpg",
					"release_date": "2024-01-01",
					"popularity": 1.0,
				}
			],
			"crew": [],
		}
		mock_tmdb_from_settings.return_value = mock_client

		client = self.client
		client.force_login(user)
		response = client.get(reverse("person_detail", args=[person.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		entry.refresh_from_db()
		self.assertEqual(entry.accent_color, "#123456")
		self.assertContains(response, "Watched: 1/1")
		self.assertContains(response, "diary-rating-stars")
		self.assertContains(response, "5 out of 5 stars")
		self.assertContains(response, "diary-icon-like")
		self.assertContains(response, "diary-icon-rewatch")
		self.assertNotContains(response, "Watched Feb 1, 2024")

	@patch("catalog.models.build_movie_accent_color", return_value="#123456")
	@patch("catalog.views.person.TMDbClient.from_settings")
	@patch("catalog.views.person.get_or_sync_person")
	def test_person_detail_does_not_match_watched_movies_by_title_only(
		self,
		mock_get_person,
		mock_tmdb_from_settings,
		mock_build_accent,
	) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="watched-title-only-user", password="pw")
		person = Person.objects.create(
			tmdb_id=102,
			name="Watched Title Only Person",
			profile_path="/profile.jpg",
			tmdb_raw={"name": "Watched Title Only Person", "external_ids": {}},
			tmdb_credits_raw={
				"cast": [
					{
						"id": 303,
						"title": "Coolie",
						"character": "Lead",
						"media_type": "movie",
						"poster_path": "/tmdb-poster.jpg",
						"release_date": "1983-02-18",
						"popularity": 1.0,
					}
				],
				"crew": [],
			},
			tmdb_last_sync_at=timezone.now(),
		)
		PersonFollow.objects.create(user=user, person=person, name=person.name, role="Actor")
		DiaryEntry.objects.create(
			user=user,
			original_title="Coolie",
			original_release_year=2025,
			watched_date=date(2026, 7, 1),
			tmdb_id=999,
			official_title="Coolie",
			poster_path="/diary-poster.jpg",
			release_date=date(2025, 1, 1),
		)
		call_count_before_view = mock_build_accent.call_count
		mock_get_person.return_value = person
		mock_client = Mock()
		mock_client.get_person_credits.return_value = {
			"cast": [
				{
					"id": 303,
					"title": "Coolie",
					"character": "Lead",
					"media_type": "movie",
					"poster_path": "/tmdb-poster.jpg",
					"release_date": "1983-02-18",
					"popularity": 1.0,
				}
			],
			"crew": [],
		}
		mock_tmdb_from_settings.return_value = mock_client

		client = self.client
		client.force_login(user)
		response = client.get(reverse("person_detail", args=[person.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "/tmdb-poster.jpg")
		self.assertNotContains(response, "/diary-poster.jpg")
		self.assertNotContains(response, "Watched on:")
		self.assertEqual(mock_build_accent.call_count, call_count_before_view)

	@patch("catalog.models.build_movie_accent_color", return_value="#ABCDEF")
	def test_diary_entry_save_persists_accent_color_when_poster_is_present(self, mock_build_accent) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="accent-diary-user", password="pw")
		entry = DiaryEntry.objects.create(
			user=user,
			original_title="Accent Diary",
			original_release_year=2024,
			watched_date=date(2024, 1, 1),
			poster_path="/poster.jpg",
		)

		self.assertEqual(entry.accent_color, "#ABCDEF")
		mock_build_accent.assert_called_once_with("/poster.jpg", fallback="#6B7280")

	def test_build_person_related_links_includes_imdb_and_socials(self) -> None:
		raw = {
			"homepage": "https://example.com",
			"imdb_id": "nm1234567",
			"external_ids": {
				"instagram_id": "example",
				"twitter_id": "example",
			},
		}

		links = build_person_related_links(7, raw)
		self.assertTrue(any(link["label"] == "TMDb" for link in links))
		self.assertTrue(any(link["label"] == "IMDb" for link in links))
		self.assertTrue(any(link["label"] == "Instagram" for link in links))

	@patch("catalog.services.TMDbClient.from_settings")
	def test_get_or_sync_company_caches_alternative_names(self, mock_from_settings) -> None:
		client = mock_from_settings.return_value
		client.get_company.return_value = {
			"id": 77,
			"name": "Example Studio",
			"logo_path": "/logo.png",
			"homepage": "https://example.com",
		}
		client.get_company_alternative_names.return_value = {
			"results": [
				{"name": "Example Studios"},
				{"name": "Example Motion Pictures"},
			],
		}

		company = get_or_sync_company(77, force=True)
		raw = company.tmdb_raw if isinstance(company.tmdb_raw, dict) else {}

		self.assertIn("alternative_names", raw)
		self.assertEqual(len((raw["alternative_names"].get("results") or [])), 2)

	def test_company_detail_exposes_alternative_names(self) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="company-related-user", password="pw")
		company = Company.objects.create(
			tmdb_id=77,
			name="Example Studio",
			logo_path="/logo.png",
			tmdb_raw={
				"name": "Example Studio",
				"alternative_names": {
					"results": [{"name": "Example Studios"}, {"name": "Example Motion Pictures"}],
				},
			},
			tmdb_last_sync_at=timezone.now(),
		)
		CompanyFollow.objects.create(user=user, company=company, name=company.name)

		with patch("catalog.views.company.get_or_sync_company", return_value=company):
			client = self.client
			client.force_login(user)
			response = client.get(reverse("company_detail", args=[company.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		self.assertIn("alternative_names", response.context)
		self.assertEqual(response.context["alternative_names"], ["Example Studios", "Example Motion Pictures"])

	@patch("catalog.services.TMDbClient.from_settings")
	def test_company_filmography_is_stored_compactly(self, mock_from_settings) -> None:
		client = mock_from_settings.return_value
		client.get_company.return_value = {
			"id": 194232,
			"name": "Apple Studios",
			"logo_path": "/oE7H93u8sy5vvW5EH3fpCp68vvB.png",
		}
		client.get_company_alternative_names.return_value = {}
		client.discover_movies_by_company.return_value = {
			"page": 1,
			"results": [
				{
					"id": 1280115,
					"title": "Way of the Warrior Kid",
					"release_date": "2026-11-19",
					"poster_path": "/poster.jpg",
					"overview": "Full payload that should not be stored",
				},
			],
			"total_pages": 1,
			"total_results": 1,
		}

		company = get_or_sync_company(194232, force=True)
		prefetch_company_filmography(company, force=True, max_pages=1)
		company.refresh_from_db(fields=["tmdb_raw"])
		raw = company.tmdb_raw if isinstance(company.tmdb_raw, dict) else {}
		pages = raw.get("discover_movies_pages")

		self.assertEqual(raw.get("name"), "Apple Studios")
		self.assertIsInstance(pages, dict)
		self.assertEqual(
			pages["1"]["results"][0],
			{
				"id": 1280115,
				"title": "Way of the Warrior Kid",
				"year": 2026,
				"release_date": "2026-11-19",
				"poster_path": "/poster.jpg",
			},
		)

	@patch("catalog.services.TMDbClient.from_settings")
	def test_company_tba_movies_are_fully_cached_after_prefetch(self, mock_from_settings) -> None:
		client = mock_from_settings.return_value
		client.get_company.return_value = {
			"id": 194232,
			"name": "Apple Studios",
			"logo_path": "/oE7H93u8sy5vvW5EH3fpCp68vvB.png",
		}
		client.discover_movies_by_company.side_effect = [
			{
				"page": 1,
				"results": [
					{"id": 1, "title": "Future One", "release_date": "2099-01-01"},
					{"id": 2, "title": "Announced One"},
					{"id": 3, "title": "Past One", "release_date": "2020-01-01"},
				],
				"total_pages": 2,
				"total_results": 5,
			},
			{
				"page": 1,
				"results": [
					{"id": 1, "title": "Future One", "release_date": "2099-01-01"},
					{"id": 2, "title": "Announced One"},
					{"id": 3, "title": "Past One", "release_date": "2020-01-01"},
				],
				"total_pages": 2,
				"total_results": 5,
			},
			{
				"page": 2,
				"results": [
					{"id": 4, "title": "Future Two", "release_date": "2100-01-01"},
					{"id": 5, "title": "Announced Two"},
				],
				"total_pages": 2,
				"total_results": 5,
			},
		]
		client.get_company_alternative_names.return_value = {}

		company = get_or_sync_company(194232, force=True)
		prefetch_company_movies(company, force=True, max_pages=1)
		company.refresh_from_db(fields=["tmdb_raw"])
		raw = company.tmdb_raw if isinstance(company.tmdb_raw, dict) else {}
		tba_movies = raw.get("tba_movies") or []
		tba_meta = raw.get("tba_scan_meta") or {}

		tba_by_id = {m.get("id"): m for m in tba_movies if isinstance(m, dict)}
		self.assertEqual(set(tba_by_id), {1, 2, 4, 5})
		self.assertEqual(
			tba_by_id[1],
			{
				"id": 1,
				"title": "Future One",
				"year": 2099,
				"release_date": "2099-01-01",
			},
		)
		self.assertEqual(tba_by_id[2], {"id": 2, "title": "Announced One"})
		self.assertEqual(
			tba_by_id[4],
			{
				"id": 4,
				"title": "Future Two",
				"year": 2100,
				"release_date": "2100-01-01",
			},
		)
		self.assertEqual(tba_by_id[5], {"id": 5, "title": "Announced Two"})
		self.assertEqual(tba_meta.get("scan_page"), 2)
		self.assertEqual(tba_meta.get("discover_total_pages"), 2)
		self.assertTrue(tba_meta.get("complete"))

	@patch("catalog.services.TMDbClient.from_settings")
	def test_company_movie_prefetch_reports_page_progress(self, mock_from_settings) -> None:
		client = mock_from_settings.return_value
		client.get_company.return_value = {
			"id": 194232,
			"name": "Apple Studios",
			"logo_path": "/oE7H93u8sy5vvW5EH3fpCp68vvB.png",
		}
		client.discover_movies_by_company.side_effect = [
			{
				"page": 1,
				"results": [
					{"id": 1, "title": "Future One", "release_date": "2099-01-01"},
				],
				"total_pages": 2,
				"total_results": 2,
			},
			{
				"page": 1,
				"results": [
					{"id": 1, "title": "Future One", "release_date": "2099-01-01"},
				],
				"total_pages": 2,
				"total_results": 2,
			},
			{
				"page": 2,
				"results": [
					{"id": 2, "title": "Future Two", "release_date": "2100-01-01"},
				],
				"total_pages": 2,
				"total_results": 2,
			},
		]
		client.get_company_alternative_names.return_value = {}

		company = get_or_sync_company(194232, force=True)
		progress_updates: list[tuple[int, int]] = []

		prefetch_company_movies(
			company,
			force=True,
			max_pages=2,
			progress_cb=lambda done, total: progress_updates.append((done, total)),
		)

		company.refresh_from_db(fields=["tmdb_raw"])
		raw = company.tmdb_raw if isinstance(company.tmdb_raw, dict) else {}
		pages = raw.get("discover_movies_pages") or {}

		self.assertEqual(progress_updates, [(1, 1)])
		self.assertIn("1", pages)
		self.assertNotIn("2", pages)
		self.assertEqual(pages["1"]["results"][0]["id"], 1)

	def test_home_page_uses_cached_company_filmography_without_tmdb_hydration(self) -> None:
		user = get_user_model().objects.create_user(username="home-company-user", password="pw")
		self.client.force_login(user)
		company = Company.objects.create(
			tmdb_id=4123,
			name="Cached Studio",
			logo_path="",
			tmdb_raw={
				"discover_movies_pages": {
					"1": {
						"results": [
							{
								"id": 1,
								"title": "Future Film",
								"year": 2099,
								"release_date": "2099-01-01",
								"poster_path": "/poster.jpg",
							}
						],
					}
				},
			},
			tmdb_last_sync_at=timezone.now(),
		)
		CompanyFollow.objects.create(user=user, company=company, name=company.name)

		with patch("catalog.tmdb.TMDbClient.from_settings", side_effect=AssertionError("TMDb should not be called")):
			response = self.client.get(reverse("home"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Cached Studio")

	@patch("catalog.views.company.get_or_sync_company")
	def test_company_detail_shows_status_beside_homepage(self, mock_get_company) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="company-status-user", password="pw")
		company = Company.objects.create(
			tmdb_id=88,
			name="Status Studio",
			logo_path="/logo.png",
			tmdb_raw={
				"name": "Status Studio",
				"homepage": "https://status.example",
				"discover_movies_pages": {
					"1": {
						"results": [
							{"id": 1, "title": "Future Project", "release_date": "2099-01-01"}
						]
					}
				},
				"tba_movies": [],
				"tba_scan_meta": {"scan_page": 1, "discover_total_pages": 1},
			},
			tmdb_last_sync_at=timezone.now(),
		)
		CompanyFollow.objects.create(user=user, company=company, name=company.name)
		mock_get_company.return_value = company

		client = self.client
		client.force_login(user)
		response = client.get(reverse("company_detail", args=[company.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'href="https://status.example"', html=False)
		self.assertContains(response, 'company-status muted', html=False)

	@patch("catalog.views.company.get_or_sync_company")
	def test_company_detail_shows_status_without_homepage(self, mock_get_company) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="company-no-homepage-user", password="pw")
		company = Company.objects.create(
			tmdb_id=89,
			name="No Homepage Studio",
			logo_path="/logo.png",
			tmdb_raw={
				"name": "No Homepage Studio",
				"discover_movies_pages": {
					"1": {
						"results": [
							{"id": 1, "title": "Future Project", "release_date": "2099-01-01"}
						]
					}
				},
				"tba_movies": [],
				"tba_scan_meta": {"scan_page": 1, "discover_total_pages": 1},
			},
			tmdb_last_sync_at=timezone.now(),
		)
		CompanyFollow.objects.create(user=user, company=company, name=company.name)
		mock_get_company.return_value = company

		client = self.client
		client.force_login(user)
		response = client.get(reverse("company_detail", args=[company.tmdb_id]))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'company-status muted', html=False)

	@patch("catalog.views.company.TMDbClient.from_settings")
	def test_company_detail_does_not_expose_status_for_non_followed_company(self, mock_from_settings) -> None:
		client = mock_from_settings.return_value
		client.get_company.return_value = {
			"id": 90,
			"name": "Public Studio",
			"logo_path": "/logo.png",
			"homepage": "https://public.example",
		}
		client.discover_movies_by_company.return_value = {"results": [], "total_pages": 1, "total_results": 0}

		user = get_user_model().objects.create_user(username="public-company-user", password="pw")
		self.client.force_login(user)

		response = self.client.get(reverse("company_detail", args=[90]))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["company_status_label"], "")

	@patch("catalog.views.follow.prefetch_company_movies")
	@patch("catalog.views.follow.prefetch_company_filmography")
	@patch("catalog.views.follow.get_or_sync_company")
	def test_company_sync_restores_discover_pages_for_studio_tabs(
		self,
		mock_get_company,
		mock_prefetch_company_filmography,
		mock_prefetch_company_movies,
	) -> None:
		User = get_user_model()
		user = User.objects.create_user(username="company-sync-user", password="pw")
		company = Company.objects.create(
			tmdb_id=92,
			name="Sync Studio",
			logo_path="/logo.png",
			tmdb_raw={"name": "Sync Studio"},
			tmdb_last_sync_at=timezone.now(),
		)
		CompanyFollow.objects.create(user=user, company=company, name=company.name)
		mock_get_company.return_value = company
		mock_prefetch_company_movies.return_value = 1

		def _prefetch_company_filmography(comp, *, force=False, max_pages=1):
			comp.tmdb_raw = {
				"name": "Sync Studio",
				"discover_movies_pages": {
					"1": {
						"results": [
							{
								"id": 777,
								"title": "Future Studio Film",
								"release_date": "2099-01-01",
								"poster_path": "/poster-777.jpg",
							}
						],
					}
				},
			}
			comp.save(update_fields=["tmdb_raw", "updated_at"])
			return 1

		mock_prefetch_company_filmography.side_effect = _prefetch_company_filmography

		self.client.force_login(user)
		response = self.client.post(reverse("company_sync", args=[company.tmdb_id]))

		self.assertEqual(response.status_code, 302)
		company.refresh_from_db(fields=["tmdb_raw"])
		raw = company.tmdb_raw if isinstance(company.tmdb_raw, dict) else {}
		pages = raw.get("discover_movies_pages") or {}
		self.assertIn("1", pages)
		self.assertEqual(pages["1"]["results"][0]["id"], 777)
		mock_prefetch_company_filmography.assert_called()

	@patch("catalog.services.TMDbClient.from_settings")
	@patch("catalog.views.company.get_or_sync_company")
	def test_company_filmography_page_hydrates_poster_on_later_pages(
		self,
		mock_get_company,
		mock_from_settings,
	) -> None:
		client = mock_from_settings.return_value
		client.discover_movies_by_company.return_value = {
			"page": 2,
			"results": [
				{"id": 321, "title": "Later Page Movie", "release_date": "2026-01-15"}
			],
			"total_pages": 2,
			"total_results": 2,
		}
		client.get_movie.return_value = {
			"id": 321,
			"title": "Later Page Movie",
			"poster_path": "/later-poster.jpg",
			"release_date": "2026-01-15",
		}

		company = Company.objects.create(
			tmdb_id=91,
			name="Poster Studio",
			logo_path="/logo.png",
			tmdb_raw={
				"name": "Poster Studio",
				"discover_movies_pages": {
					"1": {
						"results": [
							{"id": 1, "title": "First Page Movie", "release_date": "2026-01-01", "poster_path": "/first.jpg"}
						]
					}
				},
			},
			tmdb_last_sync_at=timezone.now(),
		)
		mock_get_company.return_value = company

		user = get_user_model().objects.create_user(username="poster-user", password="pw")
		CompanyFollow.objects.create(user=user, company=company, name=company.name)
		self.client.force_login(user)
		cache.clear()

		response = self.client.get(
			reverse("company_filmography_page", args=[company.tmdb_id]),
			{"tab": "released", "page": 2},
		)

		self.assertEqual(response.status_code, 200)
		payload = response.json()
		self.assertEqual(payload["items"][0]["poster_path"], "/later-poster.jpg")
		client.get_movie.assert_called_once_with(321)

	@patch("catalog.views.company.get_or_sync_company")
	@patch("catalog.services.TMDbClient.from_settings")
	def test_company_tba_filmography_page_loads_directly_from_tmdb(
		self,
		mock_from_settings,
		mock_get_company,
	) -> None:
		client = mock_from_settings.return_value
		client.discover_movies_by_company.return_value = {
			"page": 1,
			"results": [
				{"id": 11, "title": "Scheduled Movie", "release_date": "2027-02-14", "poster_path": "/skip.jpg"},
				{"id": 12, "title": "Announced Movie", "poster_path": "/tmdb.jpg"},
				{"id": 13, "title": "Expired Movie", "release_date": "2024-01-01", "poster_path": "/skip-too.jpg"},
			],
			"total_pages": 3,
			"total_results": 9,
		}

		company = Company.objects.create(
			tmdb_id=92,
			name="Direct TBA Studio",
			logo_path="/logo.png",
			tmdb_raw={
				"name": "Direct TBA Studio",
				"tba_movies": [
					{"id": 99, "title": "Cached TBA Movie", "poster_path": "/cached.jpg"},
				],
			},
			tmdb_last_sync_at=timezone.now(),
		)
		mock_get_company.return_value = company

		user = get_user_model().objects.create_user(username="tba-user", password="pw")
		CompanyFollow.objects.create(user=user, company=company, name=company.name)
		self.client.force_login(user)
		cache.clear()

		response = self.client.get(
			reverse("company_filmography_page", args=[company.tmdb_id]),
			{"tab": "tba", "page": 1},
		)

		self.assertEqual(response.status_code, 200)
		payload = response.json()
		self.assertEqual(payload["source"], "tba")
		self.assertEqual([item["id"] for item in payload["items"]], [12])
		self.assertEqual(payload["items"][0]["poster_path"], "/tmdb.jpg")
		client.discover_movies_by_company.assert_called_once()

	@patch("catalog.services.TMDbClient.from_settings")
	def test_get_or_sync_person_caches_external_ids(self, mock_from_settings) -> None:
		client = mock_from_settings.return_value
		client.get_person.return_value = {
			"id": 7,
			"name": "Example Person",
			"profile_path": "/profile.jpg",
			"homepage": "https://example.com",
			"imdb_id": "nm1234567",
		}
		client.get_person_credits.return_value = {"cast": []}
		client.get_person_external_ids.return_value = {
			"instagram_id": "example",
			"twitter_id": "example",
		}

		person = get_or_sync_person(7, force=True)
		raw = person.tmdb_raw if isinstance(person.tmdb_raw, dict) else {}

		self.assertIn("external_ids", raw)
		self.assertEqual(raw["external_ids"].get("instagram_id"), "example")

		links = build_person_related_links(7, raw)
		self.assertTrue(any(link["label"] == "TMDb" for link in links))
		self.assertTrue(any(link["label"] == "Instagram" for link in links))

	@patch("catalog.views.movie.purge_stale_movies")
	@patch("catalog.views.movie.TMDbClient.from_settings")
	@patch("catalog.views.movie.get_or_sync_movie")
	def test_movie_detail_triggers_stale_movie_purge(self, mock_get_or_sync_movie, mock_from_settings, mock_purge_stale_movies) -> None:
		user = get_user_model().objects.create_user(username="movie-purge-user", password="pw")
		self.client.force_login(user)

		movie = Movie.objects.create(tmdb_id=1, title="Example Movie")
		mock_get_or_sync_movie.return_value = movie
		mock_from_settings.return_value.get_configuration_countries.return_value = []
		mock_from_settings.return_value.get_movie_alternative_titles.return_value = {}
		mock_from_settings.return_value.get_movie_videos.return_value = {}
		mock_from_settings.return_value.get_movie_credits.return_value = {"cast": [], "crew": []}
		mock_from_settings.return_value.get_movie.return_value = {"id": 1, "title": "Example Movie", "release_date": "2026-01-01"}

		response = self.client.get(reverse("movie_detail", args=[1]))

		self.assertEqual(response.status_code, 200)
		mock_purge_stale_movies.assert_called_once_with()

	@patch("catalog.views.movie.purge_stale_movies")
	@patch("catalog.views.movie.TMDbClient.from_settings")
	@patch("catalog.views.movie.get_or_sync_movie")
	def test_movie_detail_prefers_diary_poster_for_watched_movie(self, mock_get_or_sync_movie, mock_from_settings, mock_purge_stale_movies) -> None:
		user = get_user_model().objects.create_user(username="movie-poster-user", password="pw")
		self.client.force_login(user)

		movie = Movie.objects.create(tmdb_id=2, title="Watched Movie", poster_path="/tmdb-poster.jpg")
		DiaryEntry.objects.create(
			user=user,
			original_title="Watched Movie",
			original_release_year=2026,
			watched_date=date(2026, 7, 1),
			tmdb_id=2,
			official_title="Watched Movie",
			poster_path="/diary-poster.jpg",
		)
		mock_get_or_sync_movie.return_value = movie
		mock_from_settings.return_value.get_configuration_countries.return_value = []
		mock_from_settings.return_value.get_movie_alternative_titles.return_value = {}
		mock_from_settings.return_value.get_movie_videos.return_value = {}
		mock_from_settings.return_value.get_movie_credits.return_value = {"cast": [], "crew": []}
		mock_from_settings.return_value.get_movie.return_value = {"id": 2, "title": "Watched Movie", "release_date": "2026-01-01"}

		response = self.client.get(reverse("movie_detail", args=[2]))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "/diary-poster.jpg")
		self.assertContains(response, "Watched on: Jul 1, 2026")
		self.assertNotContains(response, "/tmdb-poster.jpg")
		mock_purge_stale_movies.assert_called_once_with()

	@patch("catalog.views.movie.purge_stale_movies")
	@patch("catalog.views.movie.TMDbClient.from_settings")
	@patch("catalog.views.movie.get_or_sync_movie")
	def test_movie_detail_watched_tab_lists_all_diary_entries(self, mock_get_or_sync_movie, mock_from_settings, mock_purge_stale_movies) -> None:
		user = get_user_model().objects.create_user(username="movie-watched-tab-user", password="pw")
		self.client.force_login(user)

		movie = Movie.objects.create(tmdb_id=3, title="Multi Watch Movie", poster_path="/tmdb-poster.jpg")
		DiaryEntry.objects.create(
			user=user,
			original_title="Multi Watch Movie",
			original_release_year=2024,
			watched_date=date(2024, 1, 5),
			rating=Decimal("4.5"),
			liked=True,
			rewatch=True,
			tmdb_id=3,
			official_title="Multi Watch Movie",
			poster_path="/diary-poster-1.jpg",
		)
		DiaryEntry.objects.create(
			user=user,
			original_title="Multi Watch Movie",
			original_release_year=2024,
			watched_date=date(2024, 6, 10),
			tmdb_id=3,
			official_title="Multi Watch Movie",
			poster_path="/diary-poster-2.jpg",
		)
		mock_get_or_sync_movie.return_value = movie
		mock_from_settings.return_value.get_configuration_countries.return_value = []
		mock_from_settings.return_value.get_movie_alternative_titles.return_value = {}
		mock_from_settings.return_value.get_movie_videos.return_value = {}
		mock_from_settings.return_value.get_movie_credits.return_value = {"cast": [], "crew": []}
		mock_from_settings.return_value.get_movie.return_value = {"id": 3, "title": "Multi Watch Movie", "release_date": "2024-01-01"}

		response = self.client.get(reverse("movie_detail", args=[3]), {"tab": "watched"})

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Watched")
		self.assertContains(response, "Watched on: Jan 5, 2024")
		self.assertContains(response, "Watched on: Jun 10, 2024")
		self.assertContains(response, "/diary-poster-1.jpg")
		self.assertContains(response, "/diary-poster-2.jpg")
		self.assertContains(response, "diary-rating-badge")
		self.assertContains(response, "diary-icon-like")
		self.assertContains(response, "diary-icon-rewatch")
		mock_purge_stale_movies.assert_called_once_with()

	@patch("catalog.views.movie.purge_stale_movies")
	@patch("catalog.views.movie.TMDbClient.from_settings")
	@patch("catalog.views.movie.get_or_sync_movie")
	def test_movie_detail_hides_followed_people_surface_without_matches(self, mock_get_or_sync_movie, mock_from_settings, mock_purge_stale_movies) -> None:
		user = get_user_model().objects.create_user(username="movie-follow-none-user", password="pw")
		self.client.force_login(user)

		movie = Movie.objects.create(
			tmdb_id=4,
			title="No Match Movie",
			tmdb_credits_raw={
				"cast": [
					{"id": 9001, "name": "Unfollowed Person", "character": "Lead", "profile_path": "/unfollowed.jpg"},
				],
				"crew": [],
			},
		)
		mock_get_or_sync_movie.return_value = movie
		mock_from_settings.return_value.get_configuration_countries.return_value = []
		mock_from_settings.return_value.get_movie_alternative_titles.return_value = {}
		mock_from_settings.return_value.get_movie_videos.return_value = {}
		mock_from_settings.return_value.get_movie_credits.return_value = movie.tmdb_credits_raw
		mock_from_settings.return_value.get_movie.return_value = {"id": 4, "title": "No Match Movie", "release_date": "2026-01-01"}

		response = self.client.get(reverse("movie_detail", args=[4]))

		self.assertEqual(response.status_code, 200)
		self.assertIsNone(response.context["followed_people_single"])
		self.assertEqual(response.context["followed_people_sheet_people"], [])
		self.assertNotContains(response, "followed-people-card")
		self.assertNotContains(response, "People You Follow")
		mock_purge_stale_movies.assert_called_once_with()

	@patch("catalog.views.movie.purge_stale_movies")
	@patch("catalog.views.movie.TMDbClient.from_settings")
	@patch("catalog.views.movie.get_or_sync_movie")
	def test_movie_detail_renders_single_followed_person_card(self, mock_get_or_sync_movie, mock_from_settings, mock_purge_stale_movies) -> None:
		user = get_user_model().objects.create_user(username="movie-follow-single-user", password="pw")
		self.client.force_login(user)

		person = Person.objects.create(
			tmdb_id=5,
			name="Christopher Nolan",
			profile_path="/nolan.jpg",
		)
		PersonFollow.objects.create(user=user, person=person, name=person.name, role="Director")
		movie = Movie.objects.create(
			tmdb_id=5,
			title="Single Match Movie",
			tmdb_credits_raw={
				"cast": [],
				"crew": [
					{"id": 5, "name": "Christopher Nolan", "job": "Director", "profile_path": "/nolan.jpg"},
				],
			},
		)
		mock_get_or_sync_movie.return_value = movie
		mock_from_settings.return_value.get_configuration_countries.return_value = []
		mock_from_settings.return_value.get_movie_alternative_titles.return_value = {}
		mock_from_settings.return_value.get_movie_videos.return_value = {}
		mock_from_settings.return_value.get_movie_credits.return_value = movie.tmdb_credits_raw
		mock_from_settings.return_value.get_movie.return_value = {"id": 5, "title": "Single Match Movie", "release_date": "2026-01-01"}

		response = self.client.get(reverse("movie_detail", args=[5]))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["followed_people_single"]["tmdb_id"], 5)
		self.assertEqual(response.context["followed_people_sheet_people"], [])
		self.assertContains(response, "followed-people-card-single")
		self.assertContains(response, "Christopher Nolan worked on this film")
		self.assertContains(response, "Director • Tap to view profile")
		self.assertNotContains(response, "Tap to see who they are")
		self.assertNotContains(response, "followed-people-sheet")
		mock_purge_stale_movies.assert_called_once_with()

	@patch("catalog.views.movie.purge_stale_movies")
	@patch("catalog.views.movie.TMDbClient.from_settings")
	@patch("catalog.views.movie.get_or_sync_movie")
	def test_movie_detail_renders_followed_people_banner_and_sheet(self, mock_get_or_sync_movie, mock_from_settings, mock_purge_stale_movies) -> None:
		user = get_user_model().objects.create_user(username="movie-follow-multi-user", password="pw")
		self.client.force_login(user)

		director_writer = Person.objects.create(tmdb_id=6, name="Alex Director", profile_path="/alex.jpg")
		writer = Person.objects.create(tmdb_id=7, name="Beth Writer", profile_path="/beth.jpg")
		cast = Person.objects.create(tmdb_id=8, name="Cara Cast", profile_path="/cara.jpg")
		crew = Person.objects.create(tmdb_id=9, name="Dana Crew", profile_path="/dana.jpg")

		for person in (director_writer, writer, cast, crew):
			PersonFollow.objects.create(user=user, person=person, name=person.name, role="Actor")

		movie = Movie.objects.create(
			tmdb_id=6,
			title="Multi Match Movie",
			tmdb_credits_raw={
				"cast": [
					{"id": 6, "name": "Alex Director", "character": "Captain", "profile_path": "/alex.jpg"},
					{"id": 8, "name": "Cara Cast", "character": "Penelope", "profile_path": "/cara.jpg"},
				],
				"crew": [
					{"id": 6, "name": "Alex Director", "job": "Director", "profile_path": "/alex.jpg"},
					{"id": 6, "name": "Alex Director", "job": "Producer", "profile_path": "/alex.jpg"},
					{"id": 7, "name": "Beth Writer", "job": "Writer", "profile_path": "/beth.jpg"},
					{"id": 9, "name": "Dana Crew", "job": "Original Music Composer", "profile_path": "/dana.jpg"},
				],
			},
		)
		mock_get_or_sync_movie.return_value = movie
		mock_from_settings.return_value.get_configuration_countries.return_value = []
		mock_from_settings.return_value.get_movie_alternative_titles.return_value = {}
		mock_from_settings.return_value.get_movie_videos.return_value = {}
		mock_from_settings.return_value.get_movie_credits.return_value = movie.tmdb_credits_raw
		mock_from_settings.return_value.get_movie.return_value = {"id": 6, "title": "Multi Match Movie", "release_date": "2026-01-01"}

		response = self.client.get(reverse("movie_detail", args=[6]))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["followed_people_sheet_count"], 4)
		self.assertEqual([p["tmdb_id"] for p in response.context["followed_people_sheet_people"]], [6, 7, 8, 9])
		self.assertEqual(response.context["followed_people_sheet_people"][0]["roles_display"], "Director • Producer • Captain")
		self.assertEqual(response.context["followed_people_sheet_people"][1]["roles_display"], "Writer")
		self.assertContains(response, "followed-people-card-banner")
		self.assertContains(response, "4 people you follow worked on this film")
		self.assertContains(response, "Tap to see who they are")
		self.assertContains(response, "People You Follow")
		self.assertContains(response, "followed-people-sheet")
		mock_purge_stale_movies.assert_called_once_with()

	def test_compact_company_filmography_command_compacts_existing_rows(self) -> None:
		company = Company.objects.create(
			tmdb_id=41077,
			name="A24",
			logo_path="/logo.png",
			tmdb_raw={
				"name": "A24",
				"discover_movies_pages": {
					"1": {
						"page": 1,
						"results": [
							{
								"id": 123,
								"title": "Example Film",
								"release_date": "2026-01-02",
								"overview": "large payload",
							},
						]
					}
				},
			},
		)

		call_command("compact_company_filmography", "--company", str(company.tmdb_id))
		company.refresh_from_db(fields=["tmdb_raw"])
		raw = company.tmdb_raw if isinstance(company.tmdb_raw, dict) else {}
		pages = raw.get("discover_movies_pages") or {}

		self.assertEqual(
			pages["1"]["results"][0],
			{
				"id": 123,
				"title": "Example Film",
				"year": 2026,
				"release_date": "2026-01-02",
			},
		)

	def test_compact_person_credits_command_compacts_existing_rows(self) -> None:
		person = Person.objects.create(
			tmdb_id=1,
			name="Example Person",
			profile_path="/profile.png",
			tmdb_raw={"name": "Example Person"},
			tmdb_credits_raw={
				"cast": [
					{
						"id": 10,
						"title": "Example Movie",
						"character": "Hero",
						"release_date": "2025-01-01",
						"popularity": 12.3,
						"media_type": "movie",
						"poster_path": "/poster.jpg",
						"backdrop_path": "/backdrop.jpg",
						"vote_count": 999,
						"vote_average": 8.1,
					},
				],
				"crew": [
					{
						"id": 11,
						"title": "Example Crew Movie",
						"job": "Dialogue",
						"release_date": "2025-01-01",
						"popularity": 9.1,
						"media_type": "movie",
						"poster_path": "/poster-11.jpg",
						"backdrop_path": "/backdrop-11.jpg",
					},
					{
						"id": 11,
						"title": "Example Crew Movie",
						"job": "Story",
						"release_date": "2025-01-01",
						"popularity": 9.1,
						"media_type": "movie",
						"poster_path": "/poster-11.jpg",
						"backdrop_path": "/backdrop-11.jpg",
					},
				],
			},
		)

		call_command("compact_person_credits", "--person", str(person.tmdb_id))
		person.refresh_from_db(fields=["tmdb_credits_raw"])
		credits = person.tmdb_credits_raw if isinstance(person.tmdb_credits_raw, dict) else {}

		self.assertEqual(
			credits["cast"][0],
			{
				"id": 10,
				"title": "Example Movie",
				"release_date": "2025-01-01",
				"popularity": 12.3,
				"media_type": "movie",
				"poster_path": "/poster.jpg",
				"backdrop_path": "/backdrop.jpg",
				"character": "Hero",
			},
		)
		self.assertEqual(len(credits["crew"]), 1)
		self.assertEqual(
			credits["crew"][0],
			{
				"id": 11,
				"title": "Example Crew Movie",
				"release_date": "2025-01-01",
				"popularity": 9.1,
				"media_type": "movie",
				"poster_path": "/poster-11.jpg",
				"backdrop_path": "/backdrop-11.jpg",
				"job": "Dialogue, Story",
			},
		)

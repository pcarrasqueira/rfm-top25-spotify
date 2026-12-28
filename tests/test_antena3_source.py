"""Public metadata only. All fixtures and catalogue entries here are invented."""
from contextlib import redirect_stderr, redirect_stdout
import datetime
import io
import json
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests
import antena3_live_to_spotify as station


NOW = datetime.datetime(2026, 12, 28, 17, 15, tzinfo=ZoneInfo("Europe/Lisbon"))
EPG = {"result": {"afternoon": [{"name": "Banca das Ideias", "sub_program": [{"name": "Subprograma"}]}]}}


def response(data, mime="text/html", status=200):
    obj = requests.Response()
    obj.status_code = status
    obj.headers.update({"Content-Type": mime, "Set-Cookie": "PRIVATE_COOKIE"})
    obj._content = data.encode() if isinstance(data, str) else json.dumps(data).encode()
    obj.encoding = "utf-8"
    return obj


def row(clock="17:10", title="Faixa sintética", artist="Artista sintético"):
    return (f'<li><span class="song-start">{clock}</span><div><span class="song-start">{clock}</span>'
            f'<p class="song-title">{title}</p><p class="song-author">{artist}</p></div></li>')


def history(*rows):
    return '<main><ul><li>Menu 17:10</li></ul><div class="ja-tocou"><ul>' + ''.join(rows) + '</ul></div></main>'


class SourceTests(unittest.TestCase):
    def run_case(self, page, epg=None, *, probe=True, now=NOW):
        if epg is None:
            epg = response(EPG, "application/json")
        endpoints = []

        def get(url, **kwargs):
            self.assertFalse(kwargs.get("auth"))
            self.assertFalse("Authorization" in kwargs["headers"])
            endpoints.append(url)
            if url == station.ANTENA3_URL:
                if isinstance(page, Exception):
                    raise page
                return page
            self.assertTrue(url.startswith(station.EPG_URL.partition("{date}")[0]))
            return epg

        class Clock(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        buf = io.StringIO()
        with (patch.object(station.requests, "get", side_effect=get),
              patch.object(station.datetime, "datetime", Clock),
              patch.object(station, "get_access_token", side_effect=AssertionError("Spotify called")),
              patch.object(station, "write_summary") as summary,
              redirect_stdout(buf), redirect_stderr(buf)):
            try:
                code = station.cli(["--probe"] if probe else [])
            except SystemExit as exc:
                code = exc.code
        return code or 0, buf.getvalue(), endpoints, summary

    def test_short_histories_and_duplicates(self):
        for count in (1, 2, 50, 51):
            with self.subTest(count=count):
                code, log, _, _ = self.run_case(response(history(*[row()] * count)))
                self.assertEqual(code, 0)
                self.assertIn(f"linhas validas={count}", log)
                self.assertIn("candidatos=1", log)

    def test_programme_only_or_old_rows_are_a_successful_empty_window(self):
        for item, counter in ((row("14:10"), "na janela=0"),
                              (row(title="BANCA DAS IDEIAS"), "programas=1"),
                              (row(artist="Subprograma"), "programas=1"),
                              (row(artist=""), "sem artista=1")):
            with self.subTest(counter=counter):
                code, log, _, _ = self.run_case(response(history(item)), probe=False)
                self.assertEqual(code, 0)
                self.assertIn(counter, log)
                self.assertIn("candidatos=0", log)

    def test_missing_invalid_or_ambiguous_list_fails_before_spotify(self):
        cases = ("<ul><li>16:40</li></ul>", history(), history(row("26:71")),
                 history(row(), "<li>unexpected markup</li>"), history(row(title="")),
                 history(row()) + history(row()),
                 history(row().replace('class="song-author"', 'class="renamed"')))
        for html in cases:
            with self.subTest(html=html):
                code, _, _, summary = self.run_case(response(html), probe=False)
                self.assertEqual(code, 1)
                self.assertIn("falha na fonte", summary.call_args.args[0][0])

    def test_html_epg_http_200_is_not_a_valid_schedule(self):
        epg = response("<title>Access denied</title><p>PRIVATE_BODY</p>")
        code, log, _, _ = self.run_case(response(history(row())), epg, probe=False)
        self.assertEqual(code, 1)
        self.assertIn("[EPG] HTTP 200; tipo=text/html", log)
        self.assertIn("pagina de acesso negado", log)
        self.assertNotIn("PRIVATE_BODY", log)
        self.assertNotIn("PRIVATE_COOKIE", log)

    def test_invalid_page_classification_never_echoes_remote_content(self):
        for html, label in (("<title>Just a moment...</title>", "verificacao"),
                            ("<p>Not available in your country. PRIVATE_BODY</p>", "restricao geografica"),
                            ("<html><script>PRIVATE_BODY</script></html>", "scripts=1")):
            with self.subTest(label=label):
                code, log, _, _ = self.run_case(response(html))
                self.assertEqual(code, 1)
                self.assertIn(label, log)
                self.assertNotIn("PRIVATE_BODY", log)

    def test_malformed_epg_payloads_fail_instead_of_polluting_the_playlist(self):
        for doc in ("{", {}, {"result": []}, {"result": {"am": []}}, {"result": {"am": [None]}},
                    {"result": {"am": [{"name": "test", "sub_program": {}}]}}):
            with self.subTest(doc=doc):
                code, _, _, _ = self.run_case(response(history(row())), response(doc, "application/json"))
                self.assertEqual(code, 1)

    def test_malformed_both_sources_preserves_both_diagnostics(self):
        page = response("<html>PRIVATE_BODY</html>", status=403)
        epg = response("<html>PRIVATE_BODY</html>", status=429)
        code, log, _, _ = self.run_case(page, epg, probe=False)
        self.assertEqual(code, 1)
        self.assertIn("Historico: HTTP 403; EPG: HTTP 429", log)
        self.assertNotIn("PRIVATE", log)

    def test_transport_failure_redacts_the_exception(self):
        code, log, _, _ = self.run_case(requests.Timeout("PRIVATE_URL"))
        self.assertEqual(code, 1)
        self.assertIn("Timeout", log)
        self.assertNotIn("PRIVATE_URL", log)

    def test_after_midnight_fetches_both_programme_lists(self):
        now = NOW.replace(hour=0, minute=15)
        code, log, endpoints, _ = self.run_case(response(history(row("23:40"), row("13:00"))), now=now)
        self.assertEqual(code, 0)
        self.assertIn("candidatos=1", log)
        self.assertEqual(endpoints, [station.ANTENA3_URL,
                                     station.EPG_URL.format(date="27-12-2026"),
                                     station.EPG_URL.format(date="28-12-2026")])


if __name__ == "__main__":
    unittest.main()

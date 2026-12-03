# Copyright (c) 2026, Akhilam Inc. and Contributors
# See license.txt

from datetime import datetime
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from biometric_integration.biometric_integration.api.base import (
	MatrixCosecApiClient,
	MatrixCosecApiError,
	parse_matrix_cosec_response,
)
from biometric_integration.biometric_integration.doctype.biometric_sync_log import biometric_sync_log
from biometric_integration.biometric_integration.doctype.biometric_sync_log.biometric_sync_log import (
	_EMPTY_STATS,
	process_device_logs_matrix_cosec,
)

MODULE = "biometric_integration.biometric_integration.doctype.biometric_sync_log.biometric_sync_log"

EVENTS = [
	{"userid": "E001", "edate": "01/11/2026", "etime": "07:39:40", "device_name": "KAMREJ"},
	{"userid": "E001", "edate": "01/11/2026", "etime": "18:02:11", "device_name": "KAMREJ"},
	{"userid": "E002", "edate": "01/11/2026", "etime": "09:00:00", "device_name": "MUMBAI"},
	{"userid": "E003", "edate": "02/11/2026", "etime": "08:15:00", "device_name": "KAMREJ"},
	{"userid": "E004", "edate": "bad-date", "etime": "08:15:00", "device_name": "KAMREJ"},
]


class TestMatrixCosecParser(FrappeTestCase):
	def tearDown(self):
		frappe.db.rollback()

	def test_parse_json_events(self):
		"""Happy Path: event-ta JSON body returns the event list."""
		body = '{"event-ta" : [{"userid":"E001","edate":"01/11/2026","etime":"07:39:40"}]}'
		self.assertEqual(parse_matrix_cosec_response(body)[0]["userid"], "E001")

	def test_parse_no_records(self):
		"""Edge Case: COSEC 'No records found' plain-text answer means an empty list."""
		self.assertEqual(parse_matrix_cosec_response("success: 0030100000 : No records found"), [])
		self.assertEqual(parse_matrix_cosec_response(""), [])

	def test_parse_failed_raises(self):
		"""Failure: 'failed:' status line (HTTP 200) must raise, not be treated as empty."""
		with self.assertRaises(MatrixCosecApiError):
			parse_matrix_cosec_response("failed: 0030101003 : Invalid command : mid")

	def test_build_url(self):
		"""Happy Path: URL uses ;-separated params and DDMMYYYY date range."""
		client = MatrixCosecApiClient.__new__(MatrixCosecApiClient)
		client.base_url = "http://cosec.example"
		url = client.build_url("2026-11-01", "2026-11-27")
		self.assertEqual(
			url,
			"http://cosec.example/cosec/api.svc/v2/event-ta?action=get;format=json;"
			"field-name=userid,edate,etime,device_name,indexno;date-range=01112026-27112026",
		)

	def test_fetch_events_uses_basic_auth(self):
		"""CRITICAL: credentials go in the Basic auth header, never in the URL."""
		client = MatrixCosecApiClient.__new__(MatrixCosecApiClient)
		client.base_url = "http://cosec.example"
		client.username, client.password = "SA", "secret"
		response = MagicMock(text="success: 0030100000 : No records found")
		with patch("biometric_integration.biometric_integration.api.base.requests.get") as get:
			get.return_value = response
			self.assertEqual(client.fetch_events("2026-11-01", "2026-11-01"), [])
		self.assertEqual(get.call_args.kwargs["auth"], ("SA", "secret"))
		self.assertNotIn("secret", get.call_args.args[0])


class TestMatrixCosecProcessor(FrappeTestCase):
	def tearDown(self):
		frappe.db.rollback()

	def _run(self, events, **kwargs):
		with (
			patch(f"{MODULE}._create_checkins", return_value=dict(_EMPTY_STATS)) as create,
			patch(f"{MODULE}._get_matrix_cosec_machine_type", return_value="OUT"),
		):
			process_device_logs_matrix_cosec(events, **kwargs)
		return create.call_args

	def test_filters_by_device(self):
		"""Happy Path: only the requested device's punches are processed."""
		call = self._run(EVENTS, device_name="KAMREJ")
		punches = call.args[0]
		self.assertEqual(set(punches), {"E001", "E003"})
		self.assertEqual(
			punches["E001"], [datetime(2026, 11, 1, 7, 39, 40), datetime(2026, 11, 1, 18, 2, 11)]
		)
		self.assertEqual(call.kwargs["device_label"], "KAMREJ")
		self.assertEqual(call.kwargs["log_type"], "OUT")
		self.assertEqual(call.kwargs["bad_lines"], 1)
		self.assertEqual(call.kwargs["total_records_received"], 3)

	def test_window_filter(self):
		"""Edge Case: regular sync trims day-granular results to [from_dt, to_dt]."""
		call = self._run(
			EVENTS,
			device_name="KAMREJ",
			from_dt="2026-11-01 08:00:00",
			to_dt="2026-11-01 23:59:59",
		)
		self.assertEqual(call.args[0], {"E001": [datetime(2026, 11, 1, 18, 2, 11)]})

	def test_empty_events(self):
		"""Edge Case: no events returns empty stats without touching the DB."""
		with patch(f"{MODULE}._create_checkins") as create:
			stats = process_device_logs_matrix_cosec([], device_name="KAMREJ")
		create.assert_not_called()
		self.assertEqual(stats["created"], 0)


class TestMatrixCosecSyncJob(FrappeTestCase):
	def tearDown(self):
		frappe.db.rollback()

	def test_missing_date_job_fetches_single_day(self):
		"""Happy Path: missing-date job fetches exactly that day and keeps the pointer."""
		client = MagicMock()
		client.get_events.return_value = EVENTS
		with (
			patch(
				"biometric_integration.biometric_integration.api.base.MatrixCosecApiClient",
				return_value=client,
			),
			patch(f"{MODULE}.process_device_logs_matrix_cosec", return_value=dict(_EMPTY_STATS)) as proc,
			patch(f"{MODULE}.update_matrix_cosec_sync_settings") as update,
			patch(f"{MODULE}._write_sync_log") as write,
		):
			biometric_sync_log._run_matrix_cosec_sync_job(
				"KAMREJ", sync_date="2026-11-01", is_missing_date=True
			)

		args = client.get_events.call_args
		self.assertEqual(str(args.args[0]), "2026-11-01")
		self.assertEqual(str(args.args[1]), "2026-11-01")
		self.assertEqual(proc.call_args.kwargs["to_dt"], "2026-11-01 23:59:59")
		update.assert_not_called()
		self.assertEqual(write.call_args.kwargs["server_type"], "Matrix Cosec")

	def test_api_failure_stops_job(self):
		"""Failure: an API error leaves the pointer untouched and writes no stats."""
		client = MagicMock()
		client.get_events.side_effect = MatrixCosecApiError("failed: x")
		with (
			patch(
				"biometric_integration.biometric_integration.api.base.MatrixCosecApiClient",
				return_value=client,
			),
			patch(f"{MODULE}.update_matrix_cosec_sync_settings") as update,
			patch(f"{MODULE}._write_sync_log") as write,
		):
			biometric_sync_log._run_matrix_cosec_sync_job("KAMREJ", last_sync_datetime="2026-11-01 10:00:00")
		update.assert_not_called()
		write.assert_not_called()

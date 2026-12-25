"""Unit tests for transfer request XLSX parser, CLI hygiene, and census hook (S2 R2, R4, R5).

All fixtures use exclusively synthetic data in memory or temporary directories.
"""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from openpyxl import Workbook

from apps.bed_management.transfer_parser import (
    EXPECTED_TRANSFER_HEADERS,
    TransferParserError,
    compute_transfer_natural_key,
    normalize_patient_record,
    parse_paginator_total,
    parse_transfer_requests_xlsx,
)
from apps.ingestion.extractors.subprocess_utils import SubprocessTimeoutError
from apps.ingestion.models import IngestionRun

BAHIA_TZ = ZoneInfo("America/Bahia")


def _build_synthetic_xlsx(
    path: Path,
    *,
    sheet_name: str = "resultList1",
    headers: tuple[str, ...] | list[str] = EXPECTED_TRANSFER_HEADERS,
    rows: list[list[object]] | None = None,
) -> Path:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    if headers:
        ws.append(list(headers))
    for row in rows or []:
        ws.append(row)
    wb.save(path)
    wb.close()
    return path


def _sample_row(
    *,
    situacao: str = "Pendente",
    data_solicitacao: object = "25/12/2026 14:30",
    acomod: str = "Enfermaria",
    infeccao: str = "Não",
    esp: str = "neu",
    professor: str = "DR SINTETICO ALFA",
    unidade: str = "0 T - SALA AMARELA ADULTO HGRS",
    leito_atual: str = "SA01A",
    leito_concedido: str = "",
    paciente: str = "9900112/3- PACIENTE SINTETICO UM",
    sexo: str = "F",
) -> list[object]:
    return [
        situacao,
        data_solicitacao,
        acomod,
        infeccao,
        esp,
        professor,
        unidade,
        leito_atual,
        leito_concedido,
        paciente,
        sexo,
    ]


class TestTransferParser:
    """R2: XLSX parsing, validation, and deterministic SHA-256 natural_key."""

    def test_parses_valid_synthetic_xlsx_and_computes_deterministic_key(
        self, tmp_path: Path
    ) -> None:
        xlsx_path = _build_synthetic_xlsx(
            tmp_path / "valid.xlsx",
            rows=[
                _sample_row(),
                _sample_row(
                    data_solicitacao=datetime(2026, 12, 25, 16, 45),
                    acomod="UTI",
                    infeccao="Sim",
                    esp="PED",
                    unidade="0 T - SALA AMARELA PED HGRS",
                    leito_atual="SP02B",
                    leito_concedido="UP01A",
                    paciente="9900223/4 - PACIENTE SINTETICO DOIS",
                    sexo="Masculino",
                ),
            ],
        )

        parsed = parse_transfer_requests_xlsx(xlsx_path, expected_total=2)

        assert len(parsed) == 2
        first = parsed[0]
        assert first.source_status == "Pendente"
        assert first.requested_at == datetime(2026, 12, 25, 14, 30, tzinfo=BAHIA_TZ)
        assert first.accommodation == "ENFERMARIA"
        assert first.has_infection is False
        assert first.specialty_code == "NEU"
        assert first.professor == "DR SINTETICO ALFA"
        assert first.origin_unit_name == "0 T - SALA AMARELA ADULTO HGRS"
        assert first.current_bed == "SA01A"
        assert first.granted_bed == ""
        assert first.patient_record == "99001123"
        assert first.patient_name == "PACIENTE SINTETICO UM"
        assert first.patient_sex == "F"
        assert len(first.natural_key) == 64

        second = parsed[1]
        assert second.requested_at == datetime(2026, 12, 25, 16, 45, tzinfo=BAHIA_TZ)
        assert second.has_infection is True
        assert second.patient_record == "99002234"
        assert second.patient_sex == "M"
        assert second.natural_key != first.natural_key

    def test_natural_key_is_deterministic_across_formatting_variations(self) -> None:
        dt = datetime(2026, 12, 25, 14, 30, tzinfo=BAHIA_TZ)
        k1 = compute_transfer_natural_key(
            patient_record="9900112/3",
            requested_at=dt,
            specialty_code="neu",
            accommodation=" enfermaria ",
            origin_unit_name="0 T - SALA  AMARELA ADULTO",
        )
        k2 = compute_transfer_natural_key(
            patient_record="99001123",
            requested_at=dt,
            specialty_code="NEU",
            accommodation="ENFERMARIA",
            origin_unit_name="0 t - sala amarela adulto",
        )
        assert k1 == k2
        assert normalize_patient_record(" 9900.112/3 ") == "99001123"

    def test_rejects_missing_resultlist1_sheet(self, tmp_path: Path) -> None:
        xlsx_path = _build_synthetic_xlsx(
            tmp_path / "wrong_sheet.xlsx",
            sheet_name="Planilha1",
            rows=[_sample_row()],
        )
        with pytest.raises(TransferParserError) as exc_info:
            parse_transfer_requests_xlsx(xlsx_path, expected_total=1)
        assert exc_info.value.reason == "missing_expected_sheet"

    def test_rejects_missing_or_extra_columns(self, tmp_path: Path) -> None:
        missing_col = list(EXPECTED_TRANSFER_HEADERS[:-1])
        xlsx_missing = _build_synthetic_xlsx(
            tmp_path / "missing_col.xlsx",
            headers=missing_col,
            rows=[_sample_row()[:-1]],
        )
        with pytest.raises(TransferParserError) as exc_info:
            parse_transfer_requests_xlsx(xlsx_missing, expected_total=1)
        assert exc_info.value.reason == "invalid_headers"

        extra_col = [*EXPECTED_TRANSFER_HEADERS, "ColunaExtra"]
        xlsx_extra = _build_synthetic_xlsx(
            tmp_path / "extra_col.xlsx",
            headers=extra_col,
            rows=[[*_sample_row(), "x"]],
        )
        with pytest.raises(TransferParserError) as exc_info2:
            parse_transfer_requests_xlsx(xlsx_extra, expected_total=1)
        assert exc_info2.value.reason == "invalid_headers"

    def test_rejects_paginator_row_count_mismatch(self, tmp_path: Path) -> None:
        xlsx_path = _build_synthetic_xlsx(
            tmp_path / "mismatch.xlsx",
            rows=[_sample_row()],
        )
        with pytest.raises(TransferParserError) as exc_info:
            parse_transfer_requests_xlsx(xlsx_path, expected_total=3)
        assert exc_info.value.reason == "row_count_mismatch"

    def test_accepts_zero_rows_when_paginator_is_zero(self, tmp_path: Path) -> None:
        xlsx_path = _build_synthetic_xlsx(
            tmp_path / "empty.xlsx",
            rows=[],
        )
        parsed = parse_transfer_requests_xlsx(xlsx_path, expected_total=0)
        assert parsed == []

    def test_rejects_invalid_date_and_patient_without_leaking_phi(
        self, tmp_path: Path
    ) -> None:
        bad_date = _build_synthetic_xlsx(
            tmp_path / "bad_date.xlsx",
            rows=[_sample_row(data_solicitacao="2026-12-25")],
        )
        with pytest.raises(TransferParserError) as exc_date:
            parse_transfer_requests_xlsx(bad_date, expected_total=1)
        assert exc_date.value.reason == "invalid_requested_at"
        assert "PACIENTE SINTETICO" not in str(exc_date.value)

        bad_pac = _build_synthetic_xlsx(
            tmp_path / "bad_pac.xlsx",
            rows=[_sample_row(paciente="PACIENTE SEM PRONTUARIO")],
        )
        with pytest.raises(TransferParserError) as exc_pac:
            parse_transfer_requests_xlsx(bad_pac, expected_total=1)
        assert exc_pac.value.reason == "invalid_patient_format"
        assert "PACIENTE SEM PRONTUARIO" not in str(exc_pac.value)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Exibindo: 1 - 10 de 25 registros", 25),
            ("Exibindo: 1 - 1 de 1 registro", 1),
            ("Exibindo: 0 - 0 de 0 registros", 0),
            ("Nenhum registro encontrado", 0),
            ("", None),
            (None, None),
            ("Formato desconhecido", None),
        ],
    )
    def test_parse_paginator_total(self, raw: str | None, expected: int | None) -> None:
        assert parse_paginator_total(raw) == expected


@pytest.mark.django_db
class TestExtractTransferRequestsCommand:
    """R4: management command cleans up tempfiles and emits zero PHI."""

    def test_command_cleans_tempfile_and_emits_zero_phi(self) -> None:
        observed_tmp_dirs: list[Path] = []
        created_xlsx_paths: list[Path] = []

        def fake_subprocess(cmd: list[str], **kwargs):
            out_idx = cmd.index("--output-dir") + 1
            out_dir = Path(cmd[out_idx])
            observed_tmp_dirs.append(out_dir)
            xlsx_path = _build_synthetic_xlsx(
                out_dir / "transfer_requests.xlsx",
                rows=[
                    _sample_row(
                        professor="DR SIGILO TESTE",
                        paciente="9988776/5- PACIENTE SIGILO TESTE",
                    )
                ],
            )
            created_xlsx_paths.append(xlsx_path)
            (out_dir / "transfer-extraction-summary.json").write_text(
                '{"expected_total": 1, "empty_confirmed": false}',
                encoding="utf-8",
            )
            return MagicMock(returncode=0, stdout="", stderr="")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch(
            "apps.bed_management.management.commands.extract_transfer_requests.run_subprocess",
            side_effect=fake_subprocess,
        ):
            call_command("extract_transfer_requests", stdout=stdout, stderr=stderr)

        out_text = stdout.getvalue()
        err_text = stderr.getvalue()
        assert "PACIENTE SIGILO TESTE" not in out_text
        assert "DR SIGILO TESTE" not in out_text
        assert "9988776" not in out_text
        assert "PACIENTE SIGILO TESTE" not in err_text
        assert "DR SIGILO TESTE" not in err_text
        assert "9988776" not in err_text
        assert "created=1" in out_text
        assert created_xlsx_paths and not created_xlsx_paths[0].exists()
        assert observed_tmp_dirs and not observed_tmp_dirs[0].exists()

    def test_command_cleans_tempfile_on_validation_failure_and_sanitizes_output(
        self,
    ) -> None:
        observed_tmp_dirs: list[Path] = []
        created_xlsx_paths: list[Path] = []

        def fake_subprocess(cmd: list[str], **kwargs):
            out_idx = cmd.index("--output-dir") + 1
            out_dir = Path(cmd[out_idx])
            observed_tmp_dirs.append(out_dir)
            xlsx_path = _build_synthetic_xlsx(
                out_dir / "transfer_requests.xlsx",
                rows=[
                    _sample_row(
                        professor="DR SIGILO ERRO",
                        paciente="9988776/5- PACIENTE SIGILO ERRO",
                    )
                ],
            )
            created_xlsx_paths.append(xlsx_path)
            # Paginator claims 5 rows, XLSX has 1 -> must fail and clean up.
            (out_dir / "transfer-extraction-summary.json").write_text(
                '{"expected_total": 5, "empty_confirmed": false}',
                encoding="utf-8",
            )
            return MagicMock(returncode=0, stdout="", stderr="")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                "apps.bed_management.management.commands.extract_transfer_requests.run_subprocess",
                side_effect=fake_subprocess,
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("extract_transfer_requests", stdout=stdout, stderr=stderr)

        assert exc_info.value.code == 1
        assert "PACIENTE SIGILO ERRO" not in stderr.getvalue()
        assert "DR SIGILO ERRO" not in stderr.getvalue()
        assert "row_count_mismatch" in stderr.getvalue()
        assert created_xlsx_paths and not created_xlsx_paths[0].exists()
        assert observed_tmp_dirs and not observed_tmp_dirs[0].exists()

    def test_command_handles_subprocess_timeout_safely(self) -> None:
        stderr = io.StringIO()
        with (
            patch(
                "apps.bed_management.management.commands.extract_transfer_requests.run_subprocess",
                side_effect=SubprocessTimeoutError(["python"], timeout=10.0),
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("extract_transfer_requests", stderr=stderr)

        assert exc_info.value.code == 1
        assert "timeout" in stderr.getvalue().lower()


@pytest.mark.django_db(transaction=True)
class TestTransferExtractionOrchestrationHook:
    """R5: transfer extraction failure never interrupts census cycle."""

    def test_transfer_extraction_exception_does_not_fail_census_cycle(self) -> None:
        from django.utils import timezone

        from apps.census.orchestration import run_single_cycle

        created_run = None

        def fake_call_command(command: str, *args, **kwargs):
            nonlocal created_run
            if command == "extract_census":
                created_run = IngestionRun.objects.create(
                    status="succeeded",
                    intent="census_extraction",
                    queued_at=timezone.now(),
                    processing_started_at=timezone.now(),
                    started_at=timezone.now(),
                    finished_at=timezone.now(),
                )
            elif command == "extract_transfer_requests":
                raise RuntimeError("AGHU transfer screen unavailable")
            return None

        with (
            patch(
                "apps.census.orchestration.call_command",
                side_effect=fake_call_command,
            ),
            patch(
                "apps.census.orchestration.observe_accepted_census_run",
                return_value={"observed": True},
            ),
        ):
            result = run_single_cycle()

        assert created_run is not None
        assert result["outcome"] == "success"
        assert result["extraction_run_id"] == created_run.pk
        assert result["transfer_requests_extraction"]["ok"] is False

    def test_transfer_extraction_system_exit_does_not_fail_census_cycle(self) -> None:
        from django.utils import timezone

        from apps.census.orchestration import run_single_cycle

        created_run = None

        def fake_call_command(command: str, *args, **kwargs):
            nonlocal created_run
            if command == "extract_census":
                created_run = IngestionRun.objects.create(
                    status="succeeded",
                    intent="census_extraction",
                    queued_at=timezone.now(),
                    processing_started_at=timezone.now(),
                    started_at=timezone.now(),
                    finished_at=timezone.now(),
                )
            elif command == "extract_transfer_requests":
                raise SystemExit(1)
            return None

        with (
            patch(
                "apps.census.orchestration.call_command",
                side_effect=fake_call_command,
            ),
            patch(
                "apps.census.orchestration.observe_accepted_census_run",
                return_value={"observed": True},
            ),
        ):
            result = run_single_cycle()

        assert created_run is not None
        assert result["outcome"] == "success"
        assert result["transfer_requests_extraction"]["ok"] is False
        assert result["transfer_requests_extraction"]["error_type"] == "SystemExit"


class TestStandaloneTransferExtractor:
    """R4: standalone Playwright script cleans staging temp dir and emits zero PHI."""

    @staticmethod
    def _import_extractor():
        import sys

        sys_path_before = list(sys.path)
        source_mod_before = sys.modules.get("source_system")
        try:
            from automation.source_system.transfer_requests import (
                extract_transfer_requests as ext,
            )

            return ext
        finally:
            sys.path[:] = sys_path_before
            if source_mod_before is None:
                sys.modules.pop("source_system", None)

    def test_assert_pending_filter_passes_when_pendente(self) -> None:
        ext = self._import_extractor()
        fake_frame = MagicMock()
        fake_frame.evaluate.return_value = "Pendente"

        ext._assert_pending_filter(fake_frame)

        fake_frame.locator.assert_called_once_with(
            '[id="situacao:situacao:inputId_input"], '
            '[id="situacao:situacao:inputId_label"]'
        )
        fake_frame.locator.return_value.first.wait_for.assert_called_once_with(
            state="attached",
            timeout=15_000,
        )

    @pytest.mark.parametrize("label", ["Todos", "", None])
    def test_assert_pending_filter_fails_closed_on_non_pending_or_missing_label(
        self, label: str | None
    ) -> None:
        ext = self._import_extractor()
        fake_frame = MagicMock()
        fake_frame.evaluate.return_value = label

        with pytest.raises(ext.TransferExtractionError) as exc_info:
            ext._assert_pending_filter(fake_frame)

        assert exc_info.value.reason == "unexpected_filter_state"

    def test_assert_pending_filter_fails_closed_when_control_attach_times_out(
        self,
    ) -> None:
        ext = self._import_extractor()
        fake_frame = MagicMock()
        fake_frame.locator.return_value.first.wait_for.side_effect = TimeoutError(
            "timeout"
        )

        with pytest.raises(ext.TransferExtractionError) as exc_info:
            ext._assert_pending_filter(fake_frame)

        assert exc_info.value.reason == "unexpected_filter_state"
        fake_frame.evaluate.assert_not_called()

    def test_main_waits_for_filter_then_ajax_idle_before_click_search(
        self, tmp_path: Path
    ) -> None:
        ext = self._import_extractor()
        staging_dir = tmp_path / "stage"
        staging_dir.mkdir()
        call_order: list[str] = []

        fake_page = MagicMock()
        fake_page.frames = []
        fake_context = MagicMock()
        fake_context.new_page.return_value = fake_page
        fake_browser = MagicMock()
        fake_browser.new_context.return_value = fake_context
        fake_pw = MagicMock()
        fake_pw.chromium.launch.return_value = fake_browser
        fake_pw_cm = MagicMock()
        fake_pw_cm.__enter__.return_value = fake_pw
        fake_pw_cm.__exit__.return_value = False
        fake_frame = MagicMock()

        env = {
            "SOURCE_SYSTEM_URL": "https://example.invalid",
            "SOURCE_SYSTEM_USERNAME": "synthetic-user",
            "SOURCE_SYSTEM_PASSWORD": "synthetic-password",
        }

        def record(name: str, return_value: object = None):
            def _fn(*args, **kwargs):
                call_order.append(name)
                return return_value

            return _fn

        with (
            patch.dict("os.environ", env, clear=False),
            patch.object(ext, "load_dotenv"),
            patch.object(ext.sys, "argv", ["extract_transfer_requests.py"]),
            patch.object(ext.tempfile, "mkdtemp", return_value=str(staging_dir)),
            patch.object(ext, "sync_playwright", return_value=fake_pw_cm),
            patch.object(ext, "bootstrap_legacy_session"),
            patch.object(ext, "fechar_dialogos_iniciais"),
            patch.object(ext, "_open_transfer_screen"),
            patch.object(ext, "_wait_for_transfer_frame", return_value=fake_frame),
            patch.object(
                ext,
                "_assert_pending_filter",
                side_effect=record("_assert_pending_filter"),
            ),
            patch.object(
                ext,
                "_wait_ajax_idle",
                side_effect=record("_wait_ajax_idle", True),
            ),
            patch.object(
                ext,
                "_click_search",
                side_effect=record("_click_search"),
            ),
            patch.object(
                ext,
                "_read_table_state",
                return_value={
                    "tbodyPresent": True,
                    "dataRowsPage1": 0,
                    "emptyMessage": True,
                    "paginatorText": "Exibindo: 0 - 0 de 0 registros",
                    "hasExportBtn": False,
                },
            ),
        ):
            rc = ext.main()

        assert rc == 0
        assert call_order == [
            "_assert_pending_filter",
            "_wait_ajax_idle",
            "_click_search",
            "_wait_ajax_idle",
        ]

    def test_standalone_extractor_cleans_staging_dir_in_finally(
        self, tmp_path: Path, capsys
    ) -> None:
        ext = self._import_extractor()

        staging_dir = tmp_path / "stage"
        staging_dir.mkdir()
        raw_download = tmp_path / "raw_download.xlsx"
        _build_synthetic_xlsx(
            raw_download,
            rows=[
                _sample_row(
                    professor="DR SIGILO PLAYWRIGHT",
                    paciente="9911223/4- PACIENTE SIGILO PLAYWRIGHT",
                )
            ],
        )

        fake_download = MagicMock()
        fake_download.path.return_value = raw_download
        fake_download_ctx = MagicMock()
        fake_download_ctx.__enter__.return_value = MagicMock(value=fake_download)
        fake_download_ctx.__exit__.return_value = False

        fake_page = MagicMock()
        fake_page.frames = []
        fake_page.expect_download.return_value = fake_download_ctx

        fake_context = MagicMock()
        fake_context.new_page.return_value = fake_page
        fake_browser = MagicMock()
        fake_browser.new_context.return_value = fake_context
        fake_pw = MagicMock()
        fake_pw.chromium.launch.return_value = fake_browser
        fake_pw_cm = MagicMock()
        fake_pw_cm.__enter__.return_value = fake_pw
        fake_pw_cm.__exit__.return_value = False

        fake_frame = MagicMock()
        env = {
            "SOURCE_SYSTEM_URL": "https://example.invalid",
            "SOURCE_SYSTEM_USERNAME": "synthetic-user",
            "SOURCE_SYSTEM_PASSWORD": "synthetic-password",
        }

        with (
            patch.dict("os.environ", env, clear=False),
            patch.object(ext, "load_dotenv"),
            patch.object(ext.sys, "argv", ["extract_transfer_requests.py"]),
            patch.object(ext.tempfile, "mkdtemp", return_value=str(staging_dir)),
            patch.object(ext, "sync_playwright", return_value=fake_pw_cm),
            patch.object(ext, "bootstrap_legacy_session"),
            patch.object(ext, "fechar_dialogos_iniciais"),
            patch.object(ext, "_open_transfer_screen"),
            patch.object(ext, "_wait_for_transfer_frame", return_value=fake_frame),
            patch.object(ext, "_wait_ajax_idle", return_value=True),
            patch.object(ext, "_assert_pending_filter"),
            patch.object(ext, "_click_search"),
            patch.object(
                ext,
                "_read_table_state",
                return_value={
                    "tbodyPresent": True,
                    "dataRowsPage1": 1,
                    "emptyMessage": False,
                    "paginatorText": "Exibindo: 1 - 1 de 1 registros",
                    "hasExportBtn": True,
                },
            ),
            patch.object(ext, "_click_export_button"),
            patch.object(ext, "_click_xls_tudo"),
        ):
            rc = ext.main()

        captured = capsys.readouterr()
        assert rc == 0
        assert "status=success expected_total=1 xlsx_rows=1" in captured.out
        assert "PACIENTE SIGILO PLAYWRIGHT" not in captured.out
        assert "DR SIGILO PLAYWRIGHT" not in captured.out
        assert "9911223" not in captured.out
        assert not staging_dir.exists()

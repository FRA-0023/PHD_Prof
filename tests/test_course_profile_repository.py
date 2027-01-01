import json
from pathlib import Path

import pytest

from src.adapters.outbound.json_course_profile_repository import JsonCourseProfileRepository
from src.core.domain.models import CourseProfile, DocumentType, NotionTarget


@pytest.fixture
def repo_file(tmp_path):
    return tmp_path / "course_profiles.json"

@pytest.fixture
def sample_profile():
    return CourseProfile(
        subject="Statistical Modelling",
        professor_type="PhD Professor in Statistical Modelling",
        doc_type=DocumentType.SLIDES,
        folder_path=Path("/tmp/stats_slides"),
        target=NotionTarget(
            database_id="db_stats_123",
            course_name="Statistical Modelling",
            database_title="Notes",
        ),
    )

def test_repo_empty_on_missing_file(repo_file):
    repo = JsonCourseProfileRepository(file_path=repo_file)
    assert repo.list_profiles() == []
    assert repo.get_profile("Statistical Modelling") is None

def test_repo_save_and_get_profile(repo_file, sample_profile):
    repo = JsonCourseProfileRepository(file_path=repo_file)
    repo.save_profile(sample_profile)

    assert repo_file.exists()

    # Retrieve by subject name
    fetched = repo.get_profile("Statistical Modelling")
    assert fetched is not None
    assert fetched.subject == "Statistical Modelling"
    assert fetched.professor_type == "PhD Professor in Statistical Modelling"
    assert fetched.doc_type == DocumentType.SLIDES
    assert fetched.folder_path == Path("/tmp/stats_slides")
    assert fetched.target.database_id == "db_stats_123"

    # Retrieve by normalized key
    by_key = repo.get_profile("statistical_modelling")
    assert by_key is not None
    assert by_key.subject == "Statistical Modelling"

    # Retrieve case-insensitive
    by_case = repo.get_profile("statistical modelling")
    assert by_case is not None

def test_repo_list_profiles_sorted(repo_file):
    repo = JsonCourseProfileRepository(file_path=repo_file)

    p1 = CourseProfile(
        subject="Text Mining",
        professor_type="PhD",
        doc_type=DocumentType.SLIDES,
        folder_path=Path("/tmp/tm"),
        target=NotionTarget(database_id="db2", course_name="TM", database_title="Notes"),
    )
    p2 = CourseProfile(
        subject="Applied Econometrics",
        professor_type="PhD",
        doc_type=DocumentType.PAPER_OR_BOOK,
        folder_path=Path("/tmp/econ"),
        target=NotionTarget(database_id="db1", course_name="Econ", database_title="Notes"),
    )

    repo.save_profile(p1)
    repo.save_profile(p2)

    profiles = repo.list_profiles()
    assert len(profiles) == 2
    assert profiles[0].subject == "Applied Econometrics"
    assert profiles[1].subject == "Text Mining"

def test_repo_delete_profile(repo_file, sample_profile):
    repo = JsonCourseProfileRepository(file_path=repo_file)
    repo.save_profile(sample_profile)

    assert repo.get_profile("Statistical Modelling") is not None
    deleted = repo.delete_profile("Statistical Modelling")
    assert deleted is True
    assert repo.get_profile("Statistical Modelling") is None
    assert repo.list_profiles() == []

def test_repo_handles_malformed_json_gracefully(repo_file):
    # ARCHITETTURA: Verifica che file JSON contenenti liste [] o testo non valido
    # non sollevino eccezioni bloccanti ma restituiscano una collezione vuota.
    repo_file.write_text("['not', 'a', 'dict']", encoding="utf-8")
    repo = JsonCourseProfileRepository(file_path=repo_file)
    assert repo.list_profiles() == []
    assert repo.get_profile("any") is None

def test_repo_skips_invalid_entries_cleanly(repo_file, sample_profile):
    # ARCHITETTURA: Verifica che la presenza di chiavi corrotte non impedisca
    # il recupero dei profili corretti (Fault Isolation a livello di record).
    data = {
        "corrupted_profile": {"bad_field": 123},  # Manca subject e target validi
        "valid_profile": sample_profile.to_dict(),
    }
    repo_file.write_text(json.dumps(data), encoding="utf-8")
    repo = JsonCourseProfileRepository(file_path=repo_file)

    profiles = repo.list_profiles()
    # Entrambi o solo quello valido vengono gestiti senza eccezioni
    assert any(p.subject == "Statistical Modelling" for p in profiles)
    assert repo.get_profile("Statistical Modelling") is not None


def test_repo_concurrent_saves_are_thread_safe(repo_file):
    import threading

    repo = JsonCourseProfileRepository(file_path=repo_file)
    errors = []

    def worker(idx: int) -> None:
        try:
            profile = CourseProfile(
                subject=f"Course {idx}",
                professor_type="PhD",
                doc_type=DocumentType.SLIDES,
                folder_path=Path(f"/tmp/course_{idx}"),
                target=NotionTarget(database_id=f"db_{idx}", course_name=f"Course {idx}", database_title="Notes"),
            )
            repo.save_profile(profile)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(repo.list_profiles()) == 12


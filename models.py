import os
from contextlib import contextmanager
from pathlib import Path

from flask import current_app
from sqlalchemy import ForeignKey, Index, LargeBinary, String, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(80), primary_key=True)
    password_hash: Mapped[str]
    role: Mapped[str]


class GlobalMachineAccess(Base):
    __tablename__ = "global_machine_access"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)


class AccountRecovery(Base):
    __tablename__ = "account_recovery"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    email: Mapped[str] = mapped_column(String(254))
    token_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    expires_at: Mapped[float]
    last_requested_at: Mapped[float]


class Assignment(Base):
    __tablename__ = "assignments"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    machine_id: Mapped[str] = mapped_column(String(32), primary_key=True)


class AccessRequest(Base):
    __tablename__ = "machine_access_requests"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    machine_id: Mapped[str] = mapped_column(String(32), primary_key=True, index=True)
    status: Mapped[str] = mapped_column(String(12))
    requested_at: Mapped[float]


class Device(Base):
    __tablename__ = "devices"
    machine_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    role: Mapped[str] = mapped_column(String(16), primary_key=True)
    camera_ready: Mapped[bool]
    last_seen: Mapped[float]
    protocol: Mapped[int]
    flashlight: Mapped[bool]
    preview_token: Mapped[str | None] = mapped_column(String(32))


class WaterTest(Base):
    __tablename__ = "water_tests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    machine_id: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[float]
    status: Mapped[str]
    institution: Mapped[str]
    title: Mapped[str]
    water_source: Mapped[str]
    location: Mapped[str]
    collection_date: Mapped[str]
    test_date: Mapped[str]
    volume: Mapped[str]
    pore_size: Mapped[str]
    researcher: Mapped[str]
    contact: Mapped[str]
    observations: Mapped[str]


class Controller(Base):
    __tablename__ = "controllers"
    machine_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    boot_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int]
    last_seen: Mapped[float]
    enabled: Mapped[bool]
    selected_pump: Mapped[int]
    running_pump: Mapped[int]
    sample_id: Mapped[str | None] = mapped_column(ForeignKey("water_tests.id"))
    command_id: Mapped[str | None] = mapped_column(String(32))
    action: Mapped[str | None] = mapped_column(String(12))
    command_revision: Mapped[int | None]
    command_expires: Mapped[float | None]
    command_status: Mapped[str | None] = mapped_column(String(12))


class ControllerCredential(Base):
    __tablename__ = "controller_credentials"
    machine_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))


class Command(Base):
    __tablename__ = "camera_commands"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    machine_id: Mapped[str] = mapped_column(String(32), index=True)
    sample_id: Mapped[str | None] = mapped_column(ForeignKey("water_tests.id"))
    action: Mapped[str]
    created_at: Mapped[float]
    expires_at: Mapped[float]
    status: Mapped[str]
    delivered_at: Mapped[float | None]
    message: Mapped[str] = mapped_column(default="")


Index("one_pending_command_per_camera", Command.machine_id, unique=True,
      sqlite_where=Command.status == "pending", postgresql_where=Command.status == "pending")


class Photograph(Base):
    __tablename__ = "photographs"
    id: Mapped[str] = mapped_column(ForeignKey("camera_commands.id"), primary_key=True)
    machine_id: Mapped[str] = mapped_column(String(32), index=True)
    sample_id: Mapped[str | None] = mapped_column(ForeignKey("water_tests.id"), index=True)
    received_at: Mapped[float]
    width: Mapped[int]
    height: Mapped[int]
    jpeg: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)


class ParticleAnalysis(Base):
    __tablename__ = "particle_analyses"
    photo_id: Mapped[str] = mapped_column(ForeignKey("photographs.id"), primary_key=True)
    status: Mapped[str] = mapped_column(String(12), index=True)
    queued_at: Mapped[float]
    attempts: Mapped[int] = mapped_column(default=0)
    lease_until: Mapped[float | None]
    claim_id: Mapped[str | None] = mapped_column(String(32))
    completed_at: Mapped[float | None]
    model_version: Mapped[str | None] = mapped_column(String(80))
    model_sha256: Mapped[str | None] = mapped_column(String(64))
    threshold: Mapped[float | None]
    detections: Mapped[str | None]
    message: Mapped[str | None]


class CaptureLabReport(Base):
    __tablename__ = "capture_lab_reports"
    photo_id: Mapped[str] = mapped_column(ForeignKey("photographs.id"), primary_key=True)
    status: Mapped[str] = mapped_column(String(12), index=True)
    available_at: Mapped[float]
    attempts: Mapped[int] = mapped_column(default=0)
    claim_id: Mapped[str | None] = mapped_column(String(32))
    completed_at: Mapped[float | None]
    model: Mapped[str | None]
    observations: Mapped[str | None]
    message: Mapped[str | None]
    image: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    pdf: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    sample_id: Mapped[str] = mapped_column(ForeignKey("water_tests.id"), index=True)
    created_at: Mapped[float]
    methodology: Mapped[str]
    interpretation: Mapped[str]
    recommendations: Mapped[str]
    reviewed_by: Mapped[str]
    pdf: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)


def init_db(app):
    url = app.config["DATABASE_URL"]
    if url.startswith(("postgres://", "postgresql://")):
        url = "postgresql+psycopg://" + url.split("://", 1)[1]
    if not url:
        Path(app.instance_path).mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{Path(app.instance_path) / 'microtrap.sqlite3'}"
    engine = create_engine(url, pool_pre_ping=True)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def configure_sqlite(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
    Base.metadata.create_all(engine)
    app.extensions["database"] = engine


@contextmanager
def database():
    with Session(current_app.extensions["database"], expire_on_commit=False) as db, db.begin():
        yield db


def env_flag(name, default="0"):
    return os.getenv(name, default).lower() in {"1", "true", "yes"}


class TrainingDataset(Base):
    __tablename__ = "training_datasets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    machine_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str]
    classes: Mapped[str]


class TrainingImage(Base):
    __tablename__ = "training_images"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    dataset_id: Mapped[str] = mapped_column(ForeignKey("training_datasets.id"), index=True)
    photo_id: Mapped[str | None] = mapped_column(ForeignKey("photographs.id"))
    name: Mapped[str]
    group_name: Mapped[str]
    split: Mapped[str]
    width: Mapped[int]
    height: Mapped[int]
    annotations: Mapped[str]
    reviewed: Mapped[bool]
    jpeg: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)


class ModelCandidate(Base):
    __tablename__ = "model_candidates"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    dataset_id: Mapped[str] = mapped_column(ForeignKey("training_datasets.id"), index=True)
    version: Mapped[str]
    provenance: Mapped[str]
    license: Mapped[str]
    input_size: Mapped[int]
    artifact_sha256: Mapped[str]
    metrics: Mapped[str]

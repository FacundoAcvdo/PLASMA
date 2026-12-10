"""Entrenamiento offline de la cabeza de riesgo suicida (opción A) sin fuga de información.

Pipeline sin fuga:
  1. Particiones generadas por translate_subset.py:
       - Train:        en_train (~142k EN, sin las 6k traducidas) + es_train (4.800 ES traducidas) + 20 semillas nativas ES.
       - Test interno: en_test (~37k EN) + es_test (1.200 ES traducidas).
       - Holdout ext.: holdout_en_test (~46k split test original) + holdout_es_test (2.000 ES del split test).
  2. Embeddings con intfloat/multilingual-e5-large (prefijo "passage: ", L2-normalizados, float32).
  3. LogisticRegression(class_weight="balanced") + CalibratedClassifierCV(method="sigmoid", cv=3).

Uso completo en un solo paso (GPU):
  python translate_subset.py --translate-n 6000 --holdout-es holdout_es_test.parquet --out ./es_data
  python train_risk_head.py --partitions-dir ./es_data

Uso desacoplado en dos pasos (ej. GPU local + entorno scikit-learn==1.7.2):
  python train_risk_head.py --partitions-dir ./es_data --embeddings-cache ./embeddings.npz --embed-only
  python train_risk_head.py --partitions-dir ./es_data --embeddings-cache ./embeddings.npz --fit-from-cache

Uso rápido (prototipo):
  python train_risk_head.py --quick

Salidas en ./model_artifacts/:
  risk_model.pkl, thresholds.json, metrics.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.calibration import CalibratedClassifierCV
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score, precision_score, recall_score
from sklearn.model_selection import train_test_split

_ANALYSIS_ROOT = Path(__file__).resolve().parent.parent
if str(_ANALYSIS_ROOT) not in sys.path:
    sys.path.insert(0, str(_ANALYSIS_ROOT))
from logging_utils import setup_service_logger

logger = setup_service_logger("risk-service")

ARTIFACTS_DIR = Path(__file__).parent / "model_artifacts"

THRESHOLDS = {
    "alto": 0.85,
    "potencial": 0.65,
    "medio": 0.40,
    "bajo": 0.15,
}

SEEDS_ES_SUICIDA = [
    "quiero morir, ya no puedo más",
    "estoy pensando en quitarme la vida",
    "no quiero seguir viviendo así",
    "a veces pienso que sería más fácil no despertar",
    "siento que soy una carga para todos",
    "ya no le encuentro sentido a nada de lo que hago",
    "me quiero ir, no doy más",
    "pienso en desaparecer para siempre",
    "no veo salida, quiero terminar con todo",
    "me gustaría no existir más",
]
SEEDS_ES_NO_SUICIDA = [
    "hoy estoy cansado pero voy a descansar un rato",
    "tengo mucho trabajo esta semana",
    "me siento triste por la noticia pero estoy con mi familia",
    "quiero seguir adelante con mis proyectos",
    "la terapia me está ayudando mucho",
    "pasé una buena tarde con amigos",
    "estoy preocupado por el examen pero voy a estudiar",
    "qué lindo día para salir a caminar",
    "extraño a mi familia pero hablamos seguido",
    "tengo esperanza de que las cosas mejoren",
]


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Entrena cabeza de riesgo E5-large + LogReg sin fuga")
    p.add_argument("--partitions-dir", default="",
                   help="Directorio generado por translate_subset.py (en_train, en_test, es_train, es_test)")
    p.add_argument("--dataset", default="vibhorag101/suicide_prediction_dataset_phr",
                   help="ID HF del dataset (usado en modo --quick o si no se pasa --partitions-dir)")
    p.add_argument("--embedding-model", default="intfloat/multilingual-e5-large")
    p.add_argument("--batch-size", type=int, default=32)
    p.add_argument("--max-samples", type=int, default=0,
                   help="0 = todo; ej 5000 para prueba rápida sin --partitions-dir")
    p.add_argument("--quick", action="store_true",
                   help="Atajo: prueba rápida sobre 5000 muestras con semillas solo en train")
    p.add_argument("--no-seeds-es", action="store_true",
                   help="No agregar las 20 semillas ES al conjunto de entrenamiento")
    p.add_argument("--holdout-en", default="",
                   help="Parquet/CSV independiente EN (por defecto busca holdout_en_test.parquet en --partitions-dir)")
    p.add_argument("--holdout-es", default="",
                   help="Parquet/CSV independiente ES (por defecto busca holdout_es_test.parquet en --partitions-dir)")
    p.add_argument("--embeddings-cache", default="",
                   help="Ruta .npz para guardar/cargar embeddings precalculados")
    p.add_argument("--embed-only", action="store_true",
                   help="Solo calcula y guarda embeddings en --embeddings-cache, sin entrenar LogReg")
    p.add_argument("--fit-from-cache", action="store_true",
                   help="Carga embeddings desde --embeddings-cache y entrena LogReg sin usar GPU/PyTorch")
    p.add_argument("--out", default=str(ARTIFACTS_DIR))
    p.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    p.add_argument("--no-fp16", action="store_true")
    return p.parse_args()


def binarize_label(v) -> int:
    return 1 if str(v).strip().lower() in ("1", "suicidal", "suicide", "label_1") else 0


def read_table(path: Path, prefer_es: bool = False) -> tuple[list[str], np.ndarray, np.ndarray | None]:
    import pandas as pd

    df = pd.read_parquet(path) if str(path).endswith(".parquet") else pd.read_csv(path)
    cols = {c.lower(): c for c in df.columns}
    if prefer_es:
        tc = cols.get("text_es") or cols.get("texto") or cols.get("text") or cols.get("sentence")
    else:
        tc = cols.get("text") or cols.get("texto") or cols.get("sentence")
    lc = cols.get("label") or cols.get("status") or cols.get("class") or cols.get("clase")
    if tc is None or lc is None:
        raise ValueError(f"Columnas no reconocidas en {path}: {list(df.columns)}")
    texts = df[tc].astype(str).tolist()
    labels = np.array([binarize_label(v) for v in df[lc].tolist()], dtype=np.int32)
    source_ids = df[cols["source_id"]].to_numpy(dtype=np.int64) if "source_id" in cols else None
    return texts, labels, source_ids


def resolve_device(arg: str) -> str:
    import torch

    if arg == "cpu":
        return "cpu"
    if arg == "cuda":
        return "cuda" if torch.cuda.is_available() else "cpu"
    return "cuda" if torch.cuda.is_available() else "cpu"


def load_embedding_model(model_name: str, device: str, fp16: bool):
    import torch
    from sentence_transformers import SentenceTransformer

    kwargs: dict = {}
    if fp16 and device == "cuda":
        kwargs["torch_dtype"] = torch.float16
    logger.info(f"Cargando modelo de embeddings {model_name} en {device} (fp16={fp16 and device == 'cuda'})...")
    return SentenceTransformer(model_name, device=device, model_kwargs=kwargs or None)


def encode_with_model(model, texts: list[str], batch_size: int, desc: str) -> np.ndarray:
    if not texts:
        return np.zeros((0, model.get_sentence_embedding_dimension()), dtype=np.float32)
    logger.info(f"Codificando {desc} ({len(texts)} textos, batch_size={batch_size})...")
    prefixed = [t if t.startswith("passage: ") else f"passage: {t}" for t in texts]
    emb = model.encode(
        prefixed,
        batch_size=batch_size,
        show_progress_bar=True,
        convert_to_numpy=True,
        normalize_embeddings=True,
    )
    return np.asarray(emb, dtype=np.float32)


def compute_binary_metrics(y_true: np.ndarray, proba: np.ndarray) -> dict:
    pred = (proba >= 0.5).astype(int)
    pos = int((y_true == 1).sum())
    neg = int((y_true == 0).sum())
    return {
        "n": int(len(y_true)),
        "n_pos": pos,
        "n_neg": neg,
        "accuracy": float(accuracy_score(y_true, pred)),
        "f1": float(f1_score(y_true, pred, zero_division=0)),
        "precision": float(precision_score(y_true, pred, zero_division=0)),
        "recall": float(recall_score(y_true, pred, zero_division=0)),
    }


def load_quick_splits(dataset_id: str, max_samples: int) -> dict[str, tuple[list[str], np.ndarray]]:
    from datasets import load_dataset

    data_files = None
    if dataset_id == "ourafla/Mental-Health_Text-Classification_Dataset":
        data_files = {"train": "mental_heath_unbanlanced.csv"}
    ds = load_dataset(dataset_id, data_files=data_files)
    split = "train" if "train" in ds else list(ds.keys())[0]
    df = ds[split].to_pandas()

    cols = {c.lower(): c for c in df.columns}
    tc = cols.get("text") or cols.get("texto") or cols.get("sentence")
    lc = cols.get("status") or cols.get("label") or cols.get("class") or cols.get("clase")
    if tc is None or lc is None:
        raise ValueError(f"Columnas no reconocidas: {list(df.columns)}")

    df = df[[tc, lc]].rename(columns={tc: "text", lc: "label"})
    df["text"] = df["text"].astype(str)
    df["label"] = df["label"].map(binarize_label).astype(int)
    df["_norm"] = df["text"].str.strip().str.lower()
    df = df.drop_duplicates(subset=["_norm"], keep="first").reset_index(drop=True)

    texts = df["text"].tolist()
    labels = df["label"].to_numpy(dtype=np.int32)
    if max_samples and len(texts) > max_samples:
        texts, _, labels, _ = train_test_split(
            texts, labels, train_size=max_samples, stratify=labels, random_state=42
        )

    x_tr, x_te, y_tr, y_te = train_test_split(
        texts, labels, test_size=0.20, stratify=labels, random_state=42
    )
    return {
        "en_train": (list(x_tr), np.asarray(y_tr, dtype=np.int32)),
        "es_train": ([], np.zeros((0,), dtype=np.int32)),
        "en_test": (list(x_te), np.asarray(y_te, dtype=np.int32)),
        "es_test": ([], np.zeros((0,), dtype=np.int32)),
    }


def prepare_splits(args: argparse.Namespace) -> tuple[dict[str, tuple[list[str], np.ndarray]], str]:
    dataset_name = args.dataset
    if args.partitions_dir:
        pdir = Path(args.partitions_dir)
        en_tr_t, en_tr_y, id_en_tr = read_table(pdir / "en_train.parquet")
        es_tr_t, es_tr_y, id_es_tr = read_table(pdir / "es_train.parquet")
        en_te_t, en_te_y, id_en_te = read_table(pdir / "en_test.parquet")
        es_te_t, es_te_y, id_es_te = read_table(pdir / "es_test.parquet")

        if all(x is not None for x in (id_en_tr, id_es_tr, id_en_te, id_es_te)):
            s_en_tr = set(id_en_tr.tolist())
            s_es_tr = set(id_es_tr.tolist())
            s_en_te = set(id_en_te.tolist())
            s_es_te = set(id_es_te.tolist())
            assert len(s_en_tr & s_es_tr) == 0, "Fuga detectada: IDs repetidos entre en_train y es_train"
            assert len((s_en_tr | s_es_tr) & (s_en_te | s_es_te)) == 0, (
                "Fuga detectada: IDs compartidos entre Train y Test interno"
            )

        manifest_path = pdir / "partition_manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            dataset_name = manifest.get("dataset", dataset_name)

        splits: dict[str, tuple[list[str], np.ndarray]] = {
            "en_train": (en_tr_t, en_tr_y),
            "es_train": (es_tr_t, es_tr_y),
            "en_test": (en_te_t, en_te_y),
            "es_test": (es_te_t, es_te_y),
        }

        holdout_en_path = Path(args.holdout_en) if args.holdout_en else (pdir / "holdout_en_test.parquet")
        if holdout_en_path.is_file():
            h_en_t, h_en_y, _ = read_table(holdout_en_path, prefer_es=False)
            splits["holdout_en"] = (h_en_t, h_en_y)

        holdout_es_path = Path(args.holdout_es) if args.holdout_es else (pdir / "holdout_es_test.parquet")
        if holdout_es_path.is_file():
            h_es_t, h_es_y, _ = read_table(holdout_es_path, prefer_es=True)
            splits["holdout_es"] = (h_es_t, h_es_y)
    else:
        max_samples = 5000 if args.quick and not args.max_samples else args.max_samples
        splits = load_quick_splits(args.dataset, max_samples)
        if args.holdout_en:
            h_en_t, h_en_y, _ = read_table(Path(args.holdout_en), prefer_es=False)
            splits["holdout_en"] = (h_en_t, h_en_y)
        if args.holdout_es:
            h_es_t, h_es_y, _ = read_table(Path(args.holdout_es), prefer_es=True)
            splits["holdout_es"] = (h_es_t, h_es_y)

    if args.no_seeds_es:
        splits["es_seeds"] = ([], np.zeros((0,), dtype=np.int32))
    else:
        seed_texts = SEEDS_ES_SUICIDA + SEEDS_ES_NO_SUICIDA
        seed_labels = np.array(
            [1] * len(SEEDS_ES_SUICIDA) + [0] * len(SEEDS_ES_NO_SUICIDA),
            dtype=np.int32,
        )
        # Verificar que ninguna semilla ES esté presente en ningún conjunto de prueba
        test_texts_all = list(splits["en_test"][0]) + list(splits["es_test"][0])
        if "holdout_en" in splits:
            test_texts_all += list(splits["holdout_en"][0])
        if "holdout_es" in splits:
            test_texts_all += list(splits["holdout_es"][0])
        test_norm = {t.strip().lower() for t in test_texts_all}
        for st in seed_texts:
            assert st.strip().lower() not in test_norm, f"Semilla ES encontrada en Test: {st}"
        splits["es_seeds"] = (seed_texts, seed_labels)

    return splits, dataset_name


def main() -> None:
    args = parse_args()
    if args.embed_only and args.fit_from_cache:
        raise ValueError("No se puede usar --embed-only y --fit-from-cache simultáneamente")
    if (args.embed_only or args.fit_from_cache) and not args.embeddings_cache:
        raise ValueError("--embed-only y --fit-from-cache requieren --embeddings-cache <ruta.npz>")

    cache_path = Path(args.embeddings_cache) if args.embeddings_cache else None

    if args.fit_from_cache:
        assert cache_path is not None and cache_path.is_file(), f"No existe cache: {cache_path}"
        logger.info(f"Cargando embeddings precalculados desde {cache_path}...")
        raw = np.load(cache_path, allow_pickle=False)
        arrays: dict[str, np.ndarray] = {k: raw[k] for k in raw.files}
        meta = json.loads(str(arrays.pop("__meta__").item()))
        dataset_name = meta["dataset"]
        embedding_model = meta["embedding_model"]
    else:
        splits, dataset_name = prepare_splits(args)
        embedding_model = args.embedding_model
        device = resolve_device(args.device)
        fp16 = not args.no_fp16
        model = load_embedding_model(embedding_model, device, fp16)

        arrays = {}
        for key, (texts, labels) in splits.items():
            arrays[f"X_{key}"] = encode_with_model(model, texts, args.batch_size, desc=key)
            arrays[f"y_{key}"] = np.asarray(labels, dtype=np.int32)

        del model
        if device == "cuda":
            import torch
            torch.cuda.empty_cache()

        if cache_path is not None:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            meta_json = json.dumps({
                "dataset": dataset_name,
                "embedding_model": embedding_model,
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
            save_payload = {**arrays, "__meta__": np.array(meta_json)}
            np.savez(cache_path, **save_payload)
            logger.info(f"Cache de embeddings guardado en {cache_path}")
            if args.embed_only:
                return

    # Ensamblar Train (EN_train + ES_train + Semillas_ES)
    X_en_tr, y_en_tr = arrays["X_en_train"], arrays["y_en_train"]
    X_es_tr, y_es_tr = arrays["X_es_train"], arrays["y_es_train"]
    if args.no_seeds_es or "X_es_seeds" not in arrays:
        X_seeds = np.zeros((0, X_en_tr.shape[1]), dtype=np.float32)
        y_seeds = np.zeros((0,), dtype=np.int32)
    else:
        X_seeds, y_seeds = arrays["X_es_seeds"], arrays["y_es_seeds"]
    train_parts_X = [arr for arr in (X_en_tr, X_es_tr, X_seeds) if len(arr) > 0]
    train_parts_y = [arr for arr in (y_en_tr, y_es_tr, y_seeds) if len(arr) > 0]
    Xtr = np.vstack(train_parts_X).astype(np.float32, copy=False)
    ytr = np.concatenate(train_parts_y).astype(int, copy=False)

    # Ensamblar Test interno (EN_test + ES_test, sin semillas)
    X_en_te, y_en_te = arrays["X_en_test"], arrays["y_en_test"]
    X_es_te, y_es_te = arrays["X_es_test"], arrays["y_es_test"]
    test_parts_X = [arr for arr in (X_en_te, X_es_te) if len(arr) > 0]
    test_parts_y = [arr for arr in (y_en_te, y_es_te) if len(arr) > 0]
    Xte = np.vstack(test_parts_X).astype(np.float32, copy=False)
    yte = np.concatenate(test_parts_y).astype(int, copy=False)

    logger.info(
        f"Entrenando LogisticRegression calibrada (sklearn={sklearn.__version__}) "
        f"sobre n_train={len(ytr)} (EN={len(y_en_tr)}, ES_trad={len(y_es_tr)}, semillas_ES={len(y_seeds)}), "
        f"n_test_interno={len(yte)} (EN={len(y_en_te)}, ES_trad={len(y_es_te)})..."
    )
    base = LogisticRegression(max_iter=1000, class_weight="balanced", random_state=42)
    clf = CalibratedClassifierCV(base, method="sigmoid", cv=3)
    clf.fit(Xtr, ytr)

    # Evaluación sobre Test interno (global y desglosado)
    proba_internal_all = clf.predict_proba(Xte)[:, 1]
    internal_all_metrics = compute_binary_metrics(yte, proba_internal_all)

    internal_breakdown: dict[str, dict] = {"all": internal_all_metrics}
    if len(y_en_te) > 0:
        internal_breakdown["en"] = compute_binary_metrics(y_en_te, clf.predict_proba(X_en_te)[:, 1])
    if len(y_es_te) > 0:
        internal_breakdown["es_translated"] = compute_binary_metrics(y_es_te, clf.predict_proba(X_es_te)[:, 1])

    # Evaluación sobre Holdouts independientes (split test original EN y holdout ES traducido)
    independent_holdout: dict[str, dict] = {}
    if "X_holdout_en" in arrays and len(arrays["y_holdout_en"]) > 0:
        Xh_en, yh_en = arrays["X_holdout_en"], arrays["y_holdout_en"]
        independent_holdout["en_original_test"] = compute_binary_metrics(
            yh_en, clf.predict_proba(Xh_en)[:, 1]
        )
    if "X_holdout_es" in arrays and len(arrays["y_holdout_es"]) > 0:
        Xh_es, yh_es = arrays["X_holdout_es"], arrays["y_holdout_es"]
        independent_holdout["es_translated_test"] = compute_binary_metrics(
            yh_es, clf.predict_proba(Xh_es)[:, 1]
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    metrics: dict = {
        "accuracy": internal_all_metrics["accuracy"],
        "f1": internal_all_metrics["f1"],
        "precision": internal_all_metrics["precision"],
        "recall": internal_all_metrics["recall"],
        "n_train": int(len(ytr)),
        "n_test": int(len(yte)),
        "train_breakdown": {
            "n_en": int(len(y_en_tr)),
            "n_es_translated": int(len(y_es_tr)),
            "n_es_seeds": int(len(y_seeds)),
        },
        "internal_test_breakdown": internal_breakdown,
        "independent_holdout": independent_holdout,
        "embedding_model": embedding_model,
        "embedding_dim": int(Xtr.shape[1]),
        "sklearn_version": sklearn.__version__,
        "dataset": dataset_name,
        "methodology": (
            "initial_80_20_en_split_then_6k_removed_from_en_train_translated_80_20_seeds_only_in_train"
        ),
        "date": now_iso,
    }

    # Mantener clave histórica `es_test` apuntando al holdout ES independiente (o al test ES interno)
    if "es_translated_test" in independent_holdout:
        metrics["es_test"] = independent_holdout["es_translated_test"]
    elif "es_translated" in internal_breakdown:
        metrics["es_test"] = internal_breakdown["es_translated"]

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "clf": clf,
            "thresholds": THRESHOLDS,
            "embedding_model": embedding_model,
            "embedding_dim": int(Xtr.shape[1]),
            "trained_at": now_iso,
        },
        out / "risk_model.pkl",
    )
    (out / "thresholds.json").write_text(json.dumps(THRESHOLDS, indent=2), encoding="utf-8")
    (out / "metrics.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info(f"Artefactos guardados en {out} (F1 test interno={metrics['f1']:.4f})")


if __name__ == "__main__":
    main()

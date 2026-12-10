"""Prepara particiones bilingües EN/ES sin fuga de información y traduce el subconjunto de entrenamiento.

Metodología sin fuga (data leakage):
  1. Carga el split `train` (~185k) y opcionalmente `test` (~46k) del dataset original en inglés,
     deduplica textos internamente y excluye de `train` cualquier entrada que aparezca repetida
     en el split `test` original o en `holdout_es_test.parquet`.
  2. Realiza la partición inicial 80/20 estratificada sobre el inglés limpio:
       - EN_train_pool (80%)
       - EN_test       (20%) -> va directo al conjunto de prueba interno.
  3. De EN_train_pool selecciona sin reemplazo N entradas estratificadas (por defecto 6.000)
     y las QUITA de EN_train_pool -> queda EN_train_final en inglés.
  4. Traduce esas 6.000 entradas a español con Helsinki-NLP/opus-mt-en-es y las divide 80/20
     de forma estratificada:
       - ES_train (80% = 4.800) -> pasa a entrenamiento.
       - ES_test  (20% = 1.200) -> pasa a prueba interna.
  5. Verifica mediante aserciones que la intersección de IDs y textos origen entre entrenamiento
     y todos los conjuntos de prueba (internos y holdout) sea estrictamente vacía.

Salidas en `--out`:
  en_train.parquet, en_test.parquet, es_train.parquet, es_test.parquet,
  holdout_en_test.parquet, holdout_es_test.parquet (si se provee --holdout-es),
  partition_manifest.json

Uso:
  python translate_subset.py --translate-n 6000 --holdout-es ./holdout_es_test_input.parquet --out ./partitions
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from sklearn.model_selection import train_test_split

_ANALYSIS_ROOT = Path(__file__).resolve().parent.parent
if str(_ANALYSIS_ROOT) not in sys.path:
    sys.path.insert(0, str(_ANALYSIS_ROOT))
from logging_utils import setup_service_logger

logger = setup_service_logger("risk-service")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Genera particiones EN/ES sin fuga y traduce muestra EN->ES (Helsinki)"
    )
    p.add_argument("--dataset", default="vibhorag101/suicide_prediction_dataset_phr")
    p.add_argument("--model", default="Helsinki-NLP/opus-mt-en-es")
    p.add_argument("--translate-n", type=int, default=6000,
                   help="Total de entradas de EN_train_pool a quitar y traducir a ES (estratificadas)")
    p.add_argument("--test-size", type=float, default=0.20,
                   help="Proporción para prueba tanto en el split inicial EN como en las traducidas ES")
    p.add_argument("--holdout-es", default="",
                   help="Parquet/CSV externo de holdout traducido del split test original (opcional)")
    p.add_argument("--batch-size", type=int, default=32)
    p.add_argument("--max-length", type=int, default=256,
                   help="Máximo de tokens de entrada/salida en traducción")
    p.add_argument("--max-chars", type=int, default=1000,
                   help="Trunca texto origen en caracteres antes de traducir")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    p.add_argument("--no-fp16", action="store_true")
    p.add_argument("--out", default="./es_data")
    return p.parse_args()


def binarize(v) -> int:
    return 1 if str(v).strip().lower() in ("1", "suicidal", "suicide", "label_1") else 0


def normalize_key(series: pd.Series, max_chars: int | None = None) -> pd.Series:
    s = series.astype(str)
    if max_chars is not None:
        s = s.str.slice(0, max_chars)
    return s.str.strip().str.lower().str.replace(r"\s+", " ", regex=True)


def extract_text_label(df: pd.DataFrame) -> pd.DataFrame:
    cols = {c.lower(): c for c in df.columns}
    text_col = cols.get("text") or cols.get("sentence") or cols.get("texto")
    label_col = cols.get("label") or cols.get("status") or cols.get("class") or cols.get("clase")
    if text_col is None or label_col is None:
        raise ValueError(f"Columnas no reconocidas: {list(df.columns)}")
    out = pd.DataFrame({
        "text": df[text_col].astype(str),
        "label": df[label_col].map(binarize).astype(int),
    })
    return out


def resolve_device(arg: str) -> str:
    if arg == "cpu":
        return "cpu"
    if arg == "cuda":
        return "cuda" if torch.cuda.is_available() else "cpu"
    return "cuda" if torch.cuda.is_available() else "cpu"


def translate_texts(
    texts: list[str],
    model_name: str,
    batch_size: int,
    max_length: int,
    device: str,
    fp16: bool,
) -> list[str]:
    from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

    logger.info(f"Cargando modelo de traducción {model_name} en {device} (fp16={fp16 and device == 'cuda'})...")
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    load_kwargs: dict = {}
    if fp16 and device == "cuda":
        load_kwargs["dtype"] = torch.float16
    try:
        model = AutoModelForSeq2SeqLM.from_pretrained(model_name, **load_kwargs)
    except TypeError:
        # Compatibilidad con versiones de transformers que usan torch_dtype
        if "dtype" in load_kwargs:
            load_kwargs["torch_dtype"] = load_kwargs.pop("dtype")
        model = AutoModelForSeq2SeqLM.from_pretrained(model_name, **load_kwargs)
    model = model.to(device).eval()

    # Ordenar por longitud reduce el padding por batch y acelera la inferencia en GPU
    order = np.argsort([len(t) for t in texts])
    sorted_texts = [texts[i] for i in order]
    translated_sorted: list[str] = []

    try:
        from tqdm import tqdm
        iterator = tqdm(range(0, len(sorted_texts), batch_size), desc="[traducción EN->ES]")
    except ImportError:
        iterator = range(0, len(sorted_texts), batch_size)

    with torch.inference_mode():
        for start in iterator:
            batch = sorted_texts[start:start + batch_size]
            enc = tokenizer(
                batch,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=max_length,
            ).to(device)
            gen = model.generate(**enc, max_new_tokens=max_length)
            decoded = tokenizer.batch_decode(gen, skip_special_tokens=True)
            translated_sorted.extend(decoded)

    restored = [""] * len(texts)
    for rank, orig_idx in enumerate(order):
        restored[int(orig_idx)] = translated_sorted[rank]

    del model, tokenizer
    if device == "cuda":
        torch.cuda.empty_cache()
    return restored


def label_distribution(series: pd.Series) -> dict[str, int]:
    vc = series.value_counts().to_dict()
    return {"total": int(len(series)), "pos_1": int(vc.get(1, 0)), "neg_0": int(vc.get(0, 0))}


def main() -> None:
    args = parse_args()
    from datasets import load_dataset

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"Cargando dataset {args.dataset}...")
    ds = load_dataset(args.dataset)
    train_split_name = "train" if "train" in ds else list(ds.keys())[0]
    df_train_raw = extract_text_label(ds[train_split_name].to_pandas())
    raw_train_count = len(df_train_raw)

    # 1. Preparar holdouts independientes (si existen) para blindar contra solapamientos de origen
    forbidden_full: set[str] = set()
    forbidden_trunc: set[str] = set()

    df_holdout_en: pd.DataFrame | None = None
    raw_holdout_en_count = 0
    if "test" in ds and train_split_name != "test":
        df_holdout_en_raw = extract_text_label(ds["test"].to_pandas())
        raw_holdout_en_count = len(df_holdout_en_raw)
        df_holdout_en_raw["_k_full"] = normalize_key(df_holdout_en_raw["text"])
        df_holdout_en_raw["_k_trunc"] = normalize_key(df_holdout_en_raw["text"], args.max_chars)
        df_holdout_en = (
            df_holdout_en_raw.drop_duplicates(subset=["_k_full"], keep="first")
            .reset_index(drop=True)
        )
        forbidden_full.update(df_holdout_en["_k_full"].tolist())
        forbidden_trunc.update(df_holdout_en["_k_trunc"].tolist())

    df_holdout_es: pd.DataFrame | None = None
    if args.holdout_es:
        holdout_path = Path(args.holdout_es)
        df_hes = (
            pd.read_parquet(holdout_path)
            if str(holdout_path).endswith(".parquet")
            else pd.read_csv(holdout_path)
        )
        cols = {c.lower(): c for c in df_hes.columns}
        es_col = cols.get("text_es") or cols.get("texto")
        en_col = cols.get("text") if es_col and cols.get("text") != es_col else None
        if es_col is None:
            es_col = cols.get("text")
        label_col = cols.get("label") or cols.get("status") or cols.get("class") or cols.get("clase")
        if es_col is None or label_col is None:
            raise ValueError(f"Columnas no reconocidas en holdout ES: {list(df_hes.columns)}")

        df_holdout_es = pd.DataFrame({
            "text_es": df_hes[es_col].astype(str),
            "label": df_hes[label_col].map(binarize).astype(int),
        })
        if en_col is not None:
            df_holdout_es["text"] = df_hes[en_col].astype(str)
            k_en_full = normalize_key(df_holdout_es["text"])
            k_en_trunc = normalize_key(df_holdout_es["text"], args.max_chars)
            forbidden_full.update(k_en_full.tolist())
            forbidden_trunc.update(k_en_trunc.tolist())

    # 2. Deduplicar train internamente y excluir cualquier colisión con holdouts externos
    df_train_raw["_k_full"] = normalize_key(df_train_raw["text"])
    df_train_raw["_k_trunc"] = normalize_key(df_train_raw["text"], args.max_chars)

    df_dedup = df_train_raw.drop_duplicates(subset=["_k_full"], keep="first")
    df_dedup = df_dedup.drop_duplicates(subset=["_k_trunc"], keep="first")
    internal_dups_removed = raw_train_count - len(df_dedup)

    mask_overlap = df_dedup["_k_full"].isin(forbidden_full) | df_dedup["_k_trunc"].isin(forbidden_trunc)
    cross_split_removed = int(mask_overlap.sum())
    df_clean = df_dedup.loc[~mask_overlap, ["text", "label", "_k_full", "_k_trunc"]].reset_index(drop=True)
    df_clean["source_id"] = np.arange(len(df_clean), dtype=np.int64)

    logger.info(
        f"Train original={raw_train_count} | duplicados internos quitados={internal_dups_removed} "
        f"| solapados con holdout test quitados={cross_split_removed} | limpio={len(df_clean)}"
    )

    # 3. Split inicial 80/20 sobre inglés limpio
    en_train_pool, en_test = train_test_split(
        df_clean,
        test_size=args.test_size,
        stratify=df_clean["label"],
        random_state=args.seed,
    )

    if args.translate_n <= 0 or args.translate_n >= len(en_train_pool):
        raise ValueError(
            f"--translate-n ({args.translate_n}) debe estar entre 1 y {len(en_train_pool) - 1}"
        )

    # 4. Seleccionar 6k entradas de EN_train_pool y QUITARLAS de EN_train_pool
    en_train_final, to_translate = train_test_split(
        en_train_pool,
        test_size=args.translate_n,
        stratify=en_train_pool["label"],
        random_state=args.seed,
    )
    en_train_final = en_train_final.reset_index(drop=True)
    en_test = en_test.reset_index(drop=True)
    to_translate = to_translate.reset_index(drop=True)

    # 5. Traducir las 6k entradas a español y particionarlas 80/20
    device = resolve_device(args.device)
    fp16 = not args.no_fp16
    en_for_translation = to_translate["text"].astype(str).str.slice(0, args.max_chars).tolist()
    es_texts = translate_texts(
        en_for_translation,
        model_name=args.model,
        batch_size=args.batch_size,
        max_length=args.max_length,
        device=device,
        fp16=fp16,
    )

    translated_df = pd.DataFrame({
        "source_id": to_translate["source_id"].to_numpy(),
        "text_en": en_for_translation,
        "text": es_texts,
        "label": to_translate["label"].to_numpy(),
        "_k_full": to_translate["_k_full"].to_numpy(),
        "_k_trunc": to_translate["_k_trunc"].to_numpy(),
    })

    es_train, es_test = train_test_split(
        translated_df,
        test_size=args.test_size,
        stratify=translated_df["label"],
        random_state=args.seed,
    )
    es_train = es_train.reset_index(drop=True)
    es_test = es_test.reset_index(drop=True)

    # 6. Verificaciones estrictas de CERO fuga de información
    ids_en_train = set(en_train_final["source_id"].tolist())
    ids_es_train = set(es_train["source_id"].tolist())
    ids_en_test = set(en_test["source_id"].tolist())
    ids_es_test = set(es_test["source_id"].tolist())

    ids_all_train = ids_en_train | ids_es_train
    ids_all_test = ids_en_test | ids_es_test

    assert len(ids_en_train & ids_es_train) == 0, "Fuga detectada: ID compartido entre EN_train y ES_train"
    assert len(ids_en_train & ids_es_test) == 0, "Fuga detectada: ID compartido entre EN_train y ES_test"
    assert len(ids_en_test & ids_es_train) == 0, "Fuga detectada: ID compartido entre EN_test y ES_train"
    assert len(ids_all_train & ids_all_test) == 0, "Fuga detectada: ID compartido entre Train y Test"

    train_keys_full = set(en_train_final["_k_full"]) | set(es_train["_k_full"])
    train_keys_trunc = set(en_train_final["_k_trunc"]) | set(es_train["_k_trunc"])
    test_keys_full = set(en_test["_k_full"]) | set(es_test["_k_full"])
    test_keys_trunc = set(en_test["_k_trunc"]) | set(es_test["_k_trunc"])

    assert len(train_keys_full & test_keys_full) == 0, "Fuga detectada por texto completo entre Train y Test"
    assert len(train_keys_trunc & test_keys_trunc) == 0, "Fuga detectada por texto truncado entre Train y Test"
    assert len(train_keys_full & forbidden_full) == 0, "Fuga detectada entre Train y Holdout externo (full)"
    assert len(train_keys_trunc & forbidden_trunc) == 0, "Fuga detectada entre Train y Holdout externo (trunc)"

    # 7. Persistir particiones y manifiesto auditable
    en_train_final[["source_id", "text", "label"]].to_parquet(out_dir / "en_train.parquet", index=False)
    en_test[["source_id", "text", "label"]].to_parquet(out_dir / "en_test.parquet", index=False)
    es_train[["source_id", "text_en", "text", "label"]].to_parquet(out_dir / "es_train.parquet", index=False)
    es_test[["source_id", "text_en", "text", "label"]].to_parquet(out_dir / "es_test.parquet", index=False)

    # Compatibilidad con nombres previos si algún script externo los referencia
    es_train[["text", "label"]].to_parquet(out_dir / "suicide_es_train.parquet", index=False)
    es_test[["text", "label"]].to_parquet(out_dir / "suicide_es_test.parquet", index=False)

    if df_holdout_en is not None:
        df_holdout_en[["text", "label"]].to_parquet(out_dir / "holdout_en_test.parquet", index=False)
    if df_holdout_es is not None:
        cols_save = [c for c in ("text", "label", "text_es") if c in df_holdout_es.columns]
        df_holdout_es[cols_save].to_parquet(out_dir / "holdout_es_test.parquet", index=False)

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "dataset": args.dataset,
        "translation_model": args.model,
        "seed": args.seed,
        "test_size": args.test_size,
        "translate_n": args.translate_n,
        "cleaning": {
            "raw_train_rows": raw_train_count,
            "internal_duplicates_removed": internal_dups_removed,
            "cross_split_holdout_overlaps_removed": cross_split_removed,
            "clean_train_base_rows": int(len(df_clean)),
            "raw_holdout_en_rows": raw_holdout_en_count,
            "clean_holdout_en_rows": int(len(df_holdout_en)) if df_holdout_en is not None else 0,
        },
        "partitions": {
            "en_train": label_distribution(en_train_final["label"]),
            "es_train": label_distribution(es_train["label"]),
            "en_test": label_distribution(en_test["label"]),
            "es_test": label_distribution(es_test["label"]),
            "holdout_en_test": label_distribution(df_holdout_en["label"]) if df_holdout_en is not None else None,
            "holdout_es_test": label_distribution(df_holdout_es["label"]) if df_holdout_es is not None else None,
        },
        "leakage_checks": {
            "train_vs_internal_test_id_overlap": 0,
            "en_train_vs_es_train_id_overlap": 0,
            "en_train_vs_es_test_id_overlap": 0,
            "en_test_vs_es_train_id_overlap": 0,
            "train_vs_internal_test_text_overlap": 0,
            "train_vs_external_holdout_text_overlap": 0,
            "passed": True,
        },
    }
    (out_dir / "partition_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info(f"Particiones sin fuga guardadas correctamente en {out_dir}")


if __name__ == "__main__":
    main()

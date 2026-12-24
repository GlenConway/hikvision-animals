"""MegaDetector finds animals, people and vehicles; SpeciesNet names the animals."""
from collections import defaultdict

from PIL import ImageDraw

from . import config

MOVING = 0.15  # share of a detected box that must have changed during the clip
UNKNOWN = "unidentified animal"
FAMILIES = {"cervidae": "deer", "felidae": "cat family", "canidae": "dog family", "sciuridae": "squirrel",
            "procyonidae": "raccoon", "leporidae": "rabbit or hare", "mustelidae": "weasel family",
            "mephitidae": "skunk", "ursidae": "bear", "corvidae": "crow family", "didelphidae": "opossum"}
FRIENDLY = {"northern raccoon": "raccoon", "domestic cat": "cat", "domestic dog": "dog", "american red squirrel": "red squirrel"}


def overlap(a, b):
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / (a[2] * a[3] + b[2] * b[3] - w * h)


def name_animal(scores):
    """scores: {taxonomy label: probability}, label = 'id;class;order;family;genus;species;common name'.

    Returns (name, score, share that is not an animal). Falls back to the family, then to bird or mammal.
    """
    species, family, klass, other = defaultdict(float), defaultdict(float), defaultdict(float), 0.0
    for label, p in scores.items():
        parts = (label.split(";") + [""] * 7)[:7]
        common = parts[6]
        if common in ("blank", "human", "vehicle") or parts[5] == "sapiens":
            other += p
            continue
        common = FRIENDLY.get(common, common)
        species[config.SPECIES_NAMES.get(common, common)] += p
        if parts[3]:
            family[parts[3]] += p
        if parts[1]:
            klass[parts[1]] += p
    for table, names, floor in ((species, {}, 0.5), (family, FAMILIES, 0.5)):
        if table:
            best = max(table, key=table.get)
            if table[best] >= floor and (table is species or best in names):
                name = names.get(best, best)
                return config.SPECIES_NAMES.get(name, name), table[best], other
    if klass.get("aves", 0) >= 0.4:
        return "bird", klass["aves"], other
    return UNKNOWN, max(species.values(), default=0.0), other


class Detector:
    def __init__(self):
        import torch
        from speciesnet import SpeciesNetClassifier, SpeciesNetDetector
        if config.THREADS:
            torch.set_num_threads(config.THREADS)
        self.finder = SpeciesNetDetector(config.MODEL)
        self.namer = SpeciesNetClassifier(config.MODEL)

    def _boxes(self, crop):
        r = self.finder.predict("crop", self.finder.preprocess(crop.image))
        if r.get("failures"):
            raise RuntimeError("the detector failed on a picture")
        return [{"kind": d["label"], "conf": float(d["conf"]), "box": [float(v) for v in d["bbox"]]}
                for d in r["detections"] if d["conf"] >= 0.15]

    def _species(self, found):
        """Weighted average over the best few pictures of the animal."""
        from speciesnet import BBox
        total, weight = defaultdict(float), 0.0
        for d in found[:5]:
            imgs = self.namer.preprocess(d["crop"].image, bboxes=[BBox(*d["box"])])
            c = self.namer.predict("crop", imgs, num_classes=None)["classifications_list"][0]
            weight += d["conf"]
            for label, p in zip(c["classes"], c["scores"]):
                total[label] += p * d["conf"]
        return name_animal({k: v / weight for k, v in total.items()})

    def check(self, crops):
        """Summary for one clip, and the picture that shows it best."""
        best, animals = {}, []
        for crop in crops:
            boxes = self._boxes(crop)
            for d in boxes:
                d["crop"], d["changed"] = crop, crop.share_changed(d["box"])
                moving = d["changed"] >= MOVING
                if d["kind"] == "animal":
                    # The same shape scored higher as a person or vehicle is not an animal.
                    if moving and not any(o["kind"] != "animal" and o["conf"] > d["conf"] and overlap(o["box"], d["box"]) > 0.4 for o in boxes):
                        animals.append(d)
                elif moving and d["conf"] > best.get(d["kind"], {"conf": 0})["conf"]:
                    best[d["kind"]] = d
        animals.sort(key=lambda d: -d["conf"])
        out = {"animal": False, "animal_conf": 0.0, "species": None, "species_score": None, "other_share": None,
               "person_conf": best.get("human", {"conf": 0})["conf"], "vehicle_conf": best.get("vehicle", {"conf": 0})["conf"]}
        show = None
        if animals:
            out["animal_conf"] = animals[0]["conf"]
            if animals[0]["conf"] >= config.MIN_CONFIDENCE:
                strong = [d for d in animals if d["conf"] >= config.MIN_CONFIDENCE / 2]
                out["species"], out["species_score"], out["other_share"] = self._species(strong)
                out["animal"] = out["other_share"] < (0.3 if out["species"] == UNKNOWN else 0.5)
                if out["animal"]:
                    show = animals[0]
        if not show and best:
            show = max(best.values(), key=lambda d: d["conf"])
        return out, self._picture(show, crops)

    @staticmethod
    def _picture(show, crops):
        if not show:
            return crops[len(crops) // 2].image
        im = show["crop"].image.copy()
        x, y, w, h = show["box"]
        ImageDraw.Draw(im).rectangle([x * im.width, y * im.height, (x + w) * im.width, (y + h) * im.height],
                                     outline="#ff5a36", width=3)
        return im

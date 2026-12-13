"""Build the Noto fallback for the Fluent-first X post renderer."""

from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont


def main() -> None:
    fonts = Path("/usr/share/fonts")
    with TTFont(fonts / "FluentEmojiColor.ttf") as fluent, TTFont(
        fonts / "noto/NotoColorEmoji.ttf", recalcTimestamp=False
    ) as noto:
        missing = set(noto.getBestCmap()) - set(fluent.getBestCmap())
        keep = missing.copy()
        # A fallback sequence also needs its shared characters, such as skin
        # tones and joiners. Let FontTools retain the corresponding ligatures.
        for line in Path("emoji-test.txt").read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            sequence = {int(code, 16) for code in line.split(";")[0].split()}
            if sequence & missing:
                keep.update(sequence)

        options = subset.Options()
        options.name_IDs = ["*"]  # Keep the original copyright and license metadata.
        subsetter = subset.Subsetter(options=options)
        subsetter.populate(unicodes=keep)
        subsetter.subset(noto)
        if not missing.issubset(noto.getBestCmap()):
            raise ValueError("Missing Noto fallback characters")
        noto.save("NotoColorEmoji.ttf")


if __name__ == "__main__":
    main()

from abc import ABC, abstractmethod
from typing import Literal, Optional, Tuple, Any


class ImageInterface(ABC):
    """
    Abstract base class for image processing engines.

    This interface defines methods for detecting and locating images or objects
    within input data (e.g., images or video frames), implementing the
    :class:`ImageInterface`.

    Implementers should handle specific input types (e.g., image bytes, file paths)
    and reference data as needed.
    """

    @abstractmethod
    def element_exist(
        self, input_data: Any, reference_data: Any
    ) -> (
        tuple[Literal[False], tuple[None, None], None]
        | tuple[Literal[True], tuple[int, int], list[tuple[int, int]]]
    ):
        """Find the location of a reference image within the input data."""
        pass

    @abstractmethod
    def find_element(
        self, input_data, image, index=None
    ) -> Optional[
        Tuple[bool, Tuple[int, int], Tuple[Tuple[int, int], Tuple[int, int]]]
    ]:
        """Locate a specific image in the input data and return detailed detection info.

        Returns ``(found, center, bounds)`` — where ``center`` is ``(x, y)`` and
        ``bounds`` is ``((x1, y1), (x2, y2))`` (top-left, bottom-right) — or ``None``
        if not found.
        """
        pass

    @abstractmethod
    def assert_elements(self, input_data, elements, rule="any") -> Optional[Tuple[bool, Any]]:
        """Assert that elements are present in the input data based on ``rule`` (``"any"`` or ``"all"``)."""
        pass

    def assert_each(self, input_data, elements) -> Tuple[list[bool], Any]:
        """Per-element presence on one frame: ``(hits, annotated_frame)`` for the last hit, or ``None``.

        The default probes each element alone; engines that derive frame artifacts can override
        it to derive them once for the whole frame.
        """
        hits, annotated = [], None
        for element in elements:
            try:
                outcome = self.assert_elements(input_data.copy(), [element], "any")
            except RuntimeError:  # TemplateMatch reports a miss by raising
                outcome = None
            found, marked = outcome if outcome is not None else (False, None)
            hits.append(bool(found))
            if found and marked is not None:
                annotated = marked
        return hits, annotated

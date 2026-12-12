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
        """Locate a specific image in the input data and return detailed detection info."""
        pass

    @abstractmethod
    def assert_elements(self, input_data, elements, rule="any") -> Optional[Tuple[bool, Any]]:
        """Assert that elements are present in the input data based on the specified rule."""
        pass

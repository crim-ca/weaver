from typing import Any, List, Optional

import multipagetiff as mtif
import numpy as np
import rasterio
from PIL import Image, UnidentifiedImageError
from rasterio.warp import transform_bounds

from weaver import ogc_definitions as ogc_def
from weaver.utils import is_crs_wgs84, validate_bbox_wgs84


def normalize_band(image_band: np.ndarray) -> np.ndarray:
    """
    Normalize a single band of an image to the range [0, 1].

    :param image_band: The image band to normalize.
    :return: The normalized image band.
    """
    band_min, band_max = image_band.min(), image_band.max()  # type: ignore  # IDE type stub error
    return (image_band - band_min) / (band_max - band_min)


class Tiff:
    """
    A class for working with TIFF files, including GeoTIFFs and multi-page TIFFs.

    :ivar file_path: The file path to the TIFF image.
    :vartype file_path: str
    :ivar dataset: The rasterio dataset for GeoTIFFs.
    :vartype dataset: rasterio.Dataset
    :ivar is_geotiff: A flag indicating whether the image is a GeoTIFF.
    :vartype is_geotiff: bool
    :ivar images: The list of image arrays for multi-page TIFFs.
    :vartype images: List[np.ndarray]
    :ivar _images: A copy of the list of image arrays.
    :vartype _images: List[np.ndarray]
    :ivar nb_bands: The number of bands in the GeoTIFF.
    :vartype nb_bands: int
    :ivar width: The width of the image.
    :vartype width: int
    :ivar height: The height of the image.
    :vartype height: int
    :ivar bands: A dictionary of band indexes and their data types.
    :vartype bands: dict
    :ivar coordinates: The coordinates for the GeoTIFF.
    :vartype coordinates: Tuple[Tuple[float, float], Tuple[float, float]]
    :ivar crs: The coordinate reference system for the GeoTIFF.
    :vartype crs: rasterio.crs.CRS
    """

    def __init__(self, file_path: str):
        """
        Initialize the Tiff object with the given file path.

        :param file_path: The file path to the TIFF image.
        """
        self.file_path = file_path
        self.dataset = rasterio.open(self.file_path)

        self.is_geotiff = self.dataset.crs is not None

        if not self.is_geotiff:
            try:
                self.images = mtif.read_stack(self.file_path)
                self._images = self.images.copy()
            except Exception as ex:
                if isinstance(ex, UnidentifiedImageError):
                    self.is_geotiff = True
                else:
                    raise

        if self.is_geotiff:
            self.nb_bands = self.dataset.count
            self.width = self.dataset.width
            self.height = self.dataset.height

            self.bands = {i: dtype for i, dtype in zip(self.dataset.indexes, self.dataset.dtypes)}
            self.coordinates = (self.dataset.transform * (0, 0), self.dataset.transform * (self.width, self.height))

            self.crs = self.dataset.crs

    def __enter__(self) -> "Tiff":
        return self

    def __exit__(self, *_: Any) -> None:
        self.dataset.close()

    @staticmethod
    def get_byte_order(file_path: str) -> Optional[str]:
        """
        Detect the byte order from the header of a TIFF/GeoTIFF file.

        :param file_path: The file path to the TIFF image.
        :return: ``little-endian``, ``big-endian`` or ``None`` if the file is not a TIFF.
        """
        try:
            with open(file_path, mode="rb") as tif:
                header = tif.read(4)
        except OSError:
            return None
        if header in (b"II*\x00", b"II+\x00"):
            return "little-endian"
        if header in (b"MM\x00*", b"MM\x00+"):
            return "big-endian"
        return None

    def get_bbox(self) -> Optional[List[float]]:
        """
        Retrieve the bounding box of a GeoTIFF as ``[minx, miny, maxx, maxy]`` longitude/latitude.

        :return: The bounding box, converted from its original CRS if needed, or ``None`` if not georeferenced.
        """
        if self.dataset.crs is None:
            return None
        bounds = self.dataset.bounds
        if not is_crs_wgs84(self.dataset.crs.to_string()):
            bounds = transform_bounds(self.dataset.crs, ogc_def.OGC_DEF_CRS_EPSG4326_SHORT, *bounds)
        return validate_bbox_wgs84(list(bounds))

    @property
    def range(self) -> range:
        """
        Get the range of valid band indexes for the TIFF file.

        :return: A range object representing valid band indexes.
        """
        return range(1, self.nb_bands + 1)

    def get_band(self, index: int) -> Optional[np.ndarray]:
        """
        Retrieve a specific band of the image by index.

        :param index: The band index to retrieve.
        :return: The band as a NumPy array, or None if not found.
        :raises RuntimeError: If the band index is invalid or data cannot be read.
        """
        if index in self.range:
            return self.dataset.read(index)
        return None

    def get_images(self, red_band: int = 1, green_band: int = 2, blue_band: int = 3) -> List[Image.Image]:
        """
        Retrieve RGB images by combining bands from a GeoTIFF or multi-page TIFF.

        :param red_band: The band index for the red channel.
        :param green_band: The band index for the green channel.
        :param blue_band: The band index for the blue channel.
        :return: A list of PIL Image objects representing the RGB image(s).
        """
        if self.is_geotiff:
            indexes = [i for i in [red_band, green_band, blue_band] if i in self.range]
            array = (
                np.dstack([normalize_band(self.get_band(idx)) for idx in indexes])
                * 255
            ).astype(np.uint8)
            if len(indexes) < 3:
                array = np.squeeze(array, axis=2)

            return [Image.fromarray(array)]
        else:
            imlist = []
            for page in self.images.pages:
                imlist.append(Image.fromarray(page))
            return imlist

from pathlib import Path
from datetime import datetime
from multiprocessing import Value
from multiprocessing.shared_memory import SharedMemory
from copy import copy
import os

import cv2
import numpy

from tracker.utils.fps import FPSCounter, FPSLimiter
from tracker.utils.image_processing import rotate_frame, flip_frame
from tracker.utils.shared_objects import SharedFlag

SHM_PREFIX = f"tracker_webcam_shm_"


class VideoAdapter:
    def __init__(self, frame: numpy.ndarray, rotate_degree: Value = None, shm_name: str = None,
                 flip_h: Value = None, flip_v: Value = None):
        """
        VideoAdapter для работы с shared memory между процессами.
        
        Args:
            frame: Исходный кадр для определения размеров
            rotate_degree: Value для хранения угла поворота (создается автоматически если None)
            shm_name: Имя shared memory (создается автоматически если None)
            flip_h: Value для хранения флага отражения по горизонтали
            flip_v: Value для хранения флага отражения по вертикали
        """
        self.height = frame.shape[0]
        self.width = frame.shape[1]
        
        if rotate_degree is None:
            rotate_degree = Value('i', 0)
        self.rotate_degree = rotate_degree
        self.flip_h = Value('b', False) if flip_h is None else flip_h
        self.flip_v = Value('b', False) if flip_v is None else flip_v
        
        self.shm_name = shm_name or f"{SHM_PREFIX}{os.getpid()}_{id(self)}"
        self.shared_memory = SharedMemory(name=self.shm_name, create=shm_name is None, size=frame.size * frame.itemsize)
        self.video_frame = None

    @property
    def flip_horizontal(self) -> bool:
        return bool(self.flip_h.value)

    @flip_horizontal.setter
    def flip_horizontal(self, value: bool):
        self.flip_h.value = bool(value)

    @property
    def flip_vertical(self) -> bool:
        return bool(self.flip_v.value)

    @flip_vertical.setter
    def flip_vertical(self, value: bool):
        self.flip_v.value = bool(value)

    def setup_video_frame(self):
        if self.video_frame is None:
            self.video_frame = numpy.ndarray((self.height, self.width, 3), dtype=numpy.uint8, buffer=self.shared_memory.buf)

    def get_ref_video_frame(self):
        if self.video_frame is None:
            raise RuntimeError("Video frame not initialized. Call setup_video_frame first.")
        frame = rotate_frame(self.video_frame, self.rotate_degree.value)
        return flip_frame(frame, horizontal=self.flip_horizontal, vertical=self.flip_vertical)

    def get_copy_video_frame(self):
        return numpy.copy(self.get_ref_video_frame())

    def get_transfer_data(self):
        return {
            'shm_name': self.shm_name,
            'height': self.height,
            'width': self.width,
            'rotate_degree': self.rotate_degree,
            'flip_h': self.flip_h,
            'flip_v': self.flip_v,
        }

    @classmethod
    def build_from_transfer_data(cls, transfer_data):
        adapter = cls.__new__(cls)
        adapter.height = transfer_data['height']
        adapter.width = transfer_data['width']
        adapter.shm_name = transfer_data['shm_name']
        adapter.shared_memory = SharedMemory(name=adapter.shm_name)
        adapter.rotate_degree = transfer_data['rotate_degree']
        adapter.flip_h = transfer_data.get('flip_h') or Value('b', False)
        adapter.flip_v = transfer_data.get('flip_v') or Value('b', False)
        adapter.video_frame = None
        adapter.setup_video_frame()
        return adapter

    def close(self):
        if hasattr(self, 'shared_memory') and self.shared_memory:
            self.shared_memory.close()

    def send_to_process(self):
        cp = copy(self)
        cp.video_frame = None
        return cp


def start_video_recording(filename, codec, fps, frame_size):
    fourcc = cv2.VideoWriter_fourcc(*codec)
    return cv2.VideoWriter(filename, fourcc, fps, frame_size)


def stream_video(camera: cv2.VideoCapture, video_adapter: VideoAdapter, recording: SharedFlag, source = 0, fps=120, resolution=640):
    codec = 'XVID'
    directory = 'video'
    recorder = None
    video_adapter.setup_video_frame()
    camera_fps = FPSCounter(1.5)
    fps_limit = FPSLimiter(fps)
    while True:
        if not fps_limit.able_to_execute():
            fps_limit.throttle()
        captured, frame = camera.read()
        if not captured:
            raise IOError("can't access camera")
        try:
            numpy.copyto(video_adapter.video_frame, frame)
            if recording:
                if recorder is None:
                    # TODO: возможно для .exe надо будет тут костыль с путями делать
                    Path(directory).mkdir(exist_ok=True)
                    filename = f'{datetime.now().strftime("%d,%m,%Y_%H;%M;%S")}.avi'
                    full_path = str(Path(directory) / Path(filename))
                    recorder = start_video_recording(full_path, codec, fps, (video_adapter.width, video_adapter.height))
                recorder.write(frame)
            else:
                if recorder is not None:
                    recorder.release()
                    recorder = None


        except TypeError:
            # the video is over
            camera = cv2.VideoCapture(source)
        camera_fps.count_frame()
        if camera_fps.able_to_calculate():
            print(f'camera fps {camera_fps.calculate()}')

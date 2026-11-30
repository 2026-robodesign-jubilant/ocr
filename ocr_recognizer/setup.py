from setuptools import find_packages, setup

package_name = 'ocr_recognizer'

setup(
    name=package_name,
    version='0.0.0',
    packages=find_packages(exclude=['test']),
    data_files=[
        ('share/ament_index/resource_index/packages',
            ['resource/' + package_name]),
        ('share/' + package_name, ['package.xml']),
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    maintainer='rebot',
    maintainer_email='dev-rebot@rebotlab.net',
    description='Read ArUco-marked paper with Claude and speak it with VOICEVOX',
    license='BSD-3-Clause',
    extras_require={
        'test': [
            'pytest',
        ],
    },
    entry_points={
        'console_scripts': [
            'ocr_node = ocr_recognizer.ocr_node:main'
        ],
    },
)

from setuptools import find_packages, setup

package_name = 'ocr_skills'

setup(
    name=package_name,
    version='0.1.0',
    packages=find_packages(exclude=['test']),
    data_files=[
        ('share/ament_index/resource_index/packages', ['resource/' + package_name]),
        ('share/' + package_name, ['package.xml']),
        ('share/' + package_name + '/config', ['config/phrases.yaml']),
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    maintainer='rebot',
    maintainer_email='dev-rebot@rebotlab.net',
    description='OCR skills (read_card, speak_card, say_*) for the behavior tree',
    license='BSD-3-Clause',
    entry_points={
        'console_scripts': [
            'skill_server = ocr_skills.skill_server:main',
        ],
    },
)

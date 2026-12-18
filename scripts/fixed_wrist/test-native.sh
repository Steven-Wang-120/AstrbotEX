#!/bin/bash
set -eo pipefail
: "${JETMAX_CONTROL_ROOT:?choose the candidate control checkout}"
: "${JETMAX_INTERFACE_SETUP:?choose a Jazzy build of jetmax_joint_interfaces}"
: "${JETMAX_TEST_PYTHON:?choose the EX test Python}"
: "${RUN_ROOT:?choose a new local evidence directory}"
source /opt/ros/jazzy/setup.bash
source "$JETMAX_INTERFACE_SETUP"
export ROS_DOMAIN_ID=182 ROS_LOCALHOST_ONLY=1
export PYTHONPATH="$PWD:$JETMAX_CONTROL_ROOT/ros2_ws/src/jetmax_joint_nodes:/usr/lib/python3/dist-packages:$PYTHONPATH"
exec "$JETMAX_TEST_PYTHON" -u scripts/fixed_wrist/native_acceptance.py

"""Fit the documented geared-jaw model to the measured PWM/gap points."""
import argparse
import json
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('model', type=Path)
    parser.add_argument('profile', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    document = json.loads(args.model.read_text())
    g = document['gripper_geometry']
    samples = json.loads(args.profile.read_text())['fixed_wrist']['close_deg_mm']
    theta, width = np.array(samples).T
    def gap(params, angles):
        zero, scale, offset = params
        q = scale * (angles-zero)
        return 2000*(g['pivot_half_span']-g['contact_inward']*np.cos(q)+g['contact_down']*np.sin(q))+offset
    # Inner-closing observations carry twice the residual weight of the opening branch.
    weights = np.where(np.isin(theta, [57,75,83]), 2.0, 1.0)
    model = least_squares(lambda p: weights*(gap(p, theta)-width), [80,-.016,0],
                          bounds=([-180,-.08,-50],[180,-.001,50])).x
    grid = np.unique(np.r_[np.arange(theta[0],theta[-1],5), theta[-1]])
    predicted = gap(model,grid)
    if not np.all(np.diff(predicted)<0):
        raise ValueError('nonmonotone_model')
    result = dict(model_provenance=document['gripper_geometry_metadata']['model_kind'],
                  zero_deg=model[0], rad_per_deg=model[1],offset_mm=model[2],
                  measured=samples, residual_mm=(gap(model,theta)-width).tolist(),
                  fitted=list(map(list,zip(grid,predicted))))
    args.output.write_text(json.dumps(result,indent=2)+'\n')


if __name__ == '__main__':
    main()

"""Small frozen nonnegative query-cost model; no evaluation-time fitting."""
import hashlib
import json
import math


FEATURES=('constant','base_rows_10k','candidate_base_rows_10k','private_rows_10k','branches')


def features(rows,k,delta_rows):
    return [1.,rows/10000.,k*rows/10000.,delta_rows/10000.,float(k)]


class CostPlanner:
    def __init__(self,model):
        self.model=model
        if model['features']!=list(FEATURES):raise ValueError('unknown feature schema')
    def choose(self,shape,rows,k,delta_rows):
        if shape not in self.model['models']:
            return dict(algorithm='independent',reason='unsupported_shape')
        x=features(rows,k,delta_rows);estimates={}
        for method,weights in self.model['models'][shape].items():
            estimates[method]=max(.001,sum(a*b for a,b in zip(x,weights)))
        candidate=min(estimates,key=estimates.get)
        choice=candidate if candidate!='independent' and estimates[candidate]*1.03<estimates['independent'] else 'independent'
        return dict(algorithm=choice,estimated_ms=estimates,
                    reason='frozen_nonnegative_cost_model',margin=1.03,model_version=self.model.get('version',1))


def fit(records):
    """Weighted NNLS coordinate descent; training only, numpy not on hot path."""
    import numpy as np
    models={};diagnostics={}
    for shape in ('join','topk'):
        models[shape]={};diagnostics[shape]={}
        for method in ('independent','branchlab'):
            selected=[r for r in records if r['shape']==shape and r['method']==method]
            x=np.asarray([features(r['metadata']['rows'],r['k'],r['metadata']['delta_rows']) for r in selected],dtype=float)
            y=np.asarray([r['cost']['wall_ms'] for r in selected],dtype=float)
            scale=np.maximum(x.max(axis=0),1);a=x/scale
            weight=1/np.maximum(y,1);a=a*weight[:,None];target=y*weight
            coef=np.zeros(x.shape[1]);ridge=1e-8
            for iteration in range(8000):
                before=coef.copy()
                for j in range(len(coef)):
                    residual=target-a@coef+a[:,j]*coef[j]
                    coef[j]=max(0.,float(a[:,j]@residual)/(float(a[:,j]@a[:,j])+ridge))
                if np.max(np.abs(coef-before))<1e-9:break
            final=coef/scale;prediction=x@final
            if not np.all(np.isfinite(final)):raise ValueError('nonfinite model')
            models[shape][method]=[float(v) for v in final]
            diagnostics[shape][method]=dict(samples=len(selected),iterations=iteration+1,
                relative_absolute_error=float(np.mean(np.abs(prediction-y)/y)))
    return dict(version=1,features=list(FEATURES),models=models,training_fit=diagnostics,
                warning='Training errors are not validation. Fixed 3% margin; no held-out refitting.')


def fit_topk_v2(join_records,topk_records):
    """Extend the frozen selector with the exact bounded-prefix Top-K path.

    New Top-K costs are trained ONLY on the completed previous batch. Join
    models keep their original training inputs. No threshold fits at runtime.
    """
    import numpy as np
    model=fit(join_records)
    model['models']['topk']={};model['training_fit']['topk']={}
    for method in ('independent','branchlab','shared_topk'):
        selected=[r for r in topk_records if r['method']==method]
        x=np.asarray([features(r['metadata']['rows'],r['k'],r['metadata']['delta_rows']) for r in selected],dtype=float)
        y=np.asarray([r['cost']['wall_ms'] for r in selected],dtype=float)
        scale=np.maximum(x.max(axis=0),1);a=x/scale
        weight=1/np.maximum(y,1);a=a*weight[:,None];target=y*weight
        coef=np.zeros(x.shape[1]);ridge=1e-8
        for iteration in range(8000):
            before=coef.copy()
            for j in range(len(coef)):
                residual=target-a@coef+a[:,j]*coef[j]
                coef[j]=max(0.,float(a[:,j]@residual)/(float(a[:,j]@a[:,j])+ridge))
            if np.max(np.abs(coef-before))<1e-9:break
        final=coef/scale;prediction=x@final
        if not np.all(np.isfinite(final)):raise ValueError('nonfinite model')
        model['models']['topk'][method]=[float(v) for v in final]
        model['training_fit']['topk'][method]=dict(samples=len(selected),iterations=iteration+1,
            relative_absolute_error=float(np.mean(np.abs(prediction-y)/y)))
    model.update(version=2,scope='restricted join and topk; fixed 3% margin; new topk operator included')
    return model

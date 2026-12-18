"""Render the stage 21 overview from reviewed CSVs in docs."""
import csv
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

root = Path(__file__).resolve().parents[2]/"docs"
def read(name):
    with (root/f"Task_21_{name}.csv").open() as f:
        return list(csv.DictReader(f))

fig,axes=plt.subplots(2,2,figsize=(11,6.8),layout="constrained")
navy,teal="#375376","#007F72"
for ax,title in zip(axes.flat,["A   Airline payments / mixed","B   Invalid decisions / 4 agents",
                              "C   Concurrent agents / 0 invalid","D   Inference delay / 1 of 4 invalid"]):
    ax.set_title(title,loc="left",weight="bold",pad=12,color="#152938")
    ax.spines[["top","right","left"]].set_visible(False)
    ax.grid(axis="y",color="#e2e8eb")
    ax.set_axisbelow(True)
    ax.tick_params(length=0,pad=6)
    ax.set_ylim(bottom=0,auto=True)
ax=axes[0,0]
values={r["mode"]:float(r["median_s"]) for r in read("main") if r["case"]=="mixed"}
labels=["2PL","OCC","SSI","MV3C*","Calvin*","Aria*","Auto"]
bars=ax.bar(labels,[values[m] for m in ("T-2PL","T-OCC","T-SSI","T-Repair","Calvin-full","Aria-full","BL-Auto")],
            color=[navy]*6+[teal],width=.68)
ax.bar_label(bars,fmt="%.1f",padding=3,fontsize=9)
ax.set_ylim(0,29)
ax.set_ylabel("Batch duration (s)")
rows={(r["mode"],int(r["agents"]),int(r["invalid"]),int(r["delay_ms"])):r for r in read("sweep")}
for ax,keys,labels,metric,ylabel in [
    (axes[0,1],[(4,k,3000) for k in range(5)],["0%","25%","50%","75%","100%"],"calls","Model calls per batch"),
    (axes[1,0],[(n,0,3000) for n in (1,2,4,8)],["1","2","4","8"],"median_s","Batch duration (s)"),
    (axes[1,1],[(4,1,d) for d in (0,500,1000,3000,5000)],["0","0.5","1","3","5"],"median_s","Batch duration (s)")]:
    for m,c,label in (("T-OCC",navy,"OCC"),("BL-Auto",teal,"Auto")):
        ax.plot([float(x) for x in labels] if metric=="median_s" else labels,
                [float(rows[m,*k][metric]) for k in keys],color=c,label=label,lw=2.3,marker="o")
    if metric=="median_s":
        ax.set_xticks([float(x) for x in labels],labels)
    ax.set_ylim(bottom=0)
    ax.set_ylabel(ylabel)
    ax.legend(frameon=False,loc="center left" if metric=="calls" else "upper left",ncol=2)
axes[1,1].set_xlabel("Seconds per model call")
axes[1,0].set_xlabel("Agents")
fig.savefig(root/"Task_21_overview.png",dpi=155)

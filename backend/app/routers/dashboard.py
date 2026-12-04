from fastapi import APIRouter, Depends, Query
from typing import Optional
from datetime import date
from app.db import get_df
from app.schemas import DashboardFilters, KPIResponse, MonthlyTrendResponse, CategoryStructureResponse, HeatmapResponse, Variant11AvgCheckResponse, DetailTableResponse
import pandas as pd
import numpy as np
import hdbscan
from sklearn.decomposition import PCA
from sklearn.preprocessing import StandardScaler


router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

def get_filters(
    date_from: Optional[date] = None, 
    date_to: Optional[date] = None,
    regions: Optional[str] = Query(None), 
    categories: Optional[str] = Query(None), 
    clinics: Optional[str] = Query(None)
) -> DashboardFilters:
    def parse_list(val: Optional[str], type_func=str) -> Optional[list]:
        if not val: return None
        return [type_func(v.strip()) for v in val.split(",") if v.strip()]
        
    return DashboardFilters(
        date_from=date_from, 
        date_to=date_to,
        regions=parse_list(regions), 
        categories=parse_list(categories),
        clinics=parse_list(clinics)
    )

def apply_filters(df: pd.DataFrame, f: DashboardFilters) -> pd.DataFrame:
    if f.date_from: df = df[df['appointment_date'] >= pd.to_datetime(f.date_from)]
    if f.date_to: df = df[df['appointment_date'] <= pd.to_datetime(f.date_to)]
    if f.regions: df = df[df['patient_region'].isin(f.regions)]
    if f.categories: df = df[df['category'].isin(f.categories)]
    if f.clinics: df = df[df['clinic_name'].isin(f.clinics)]
    return df

@router.get("/kpis", response_model=KPIResponse)
async def get_kpis(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    rev = df['revenue'].sum()
    gross = df['revenue_gross'].sum()
    return KPIResponse(
        total_revenue=round(rev, 2),
        total_operations=len(df),
        unique_clients=df['patient_id'].nunique(),
        avg_check=round(rev / len(df), 2) if len(df) > 0 else 0,
        weighted_discount_pct=round((gross - rev) / gross * 100, 2) if gross > 0 else 0
    )

@router.get("/trends/monthly", response_model=MonthlyTrendResponse)
async def get_monthly_trend(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    monthly = df.groupby(df['month'].dt.to_period('M'))['revenue'].sum().sort_index()
    return MonthlyTrendResponse(
        months=[str(p) for p in monthly.index],
        revenue=monthly.values.tolist(),
        min_month_idx=int(monthly.values.argmin()),
        max_month_idx=int(monthly.values.argmax())
    )

@router.get("/structure/categories", response_model=CategoryStructureResponse)
async def get_category_structure(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    cat_rev = df.groupby('category')['revenue'].sum().sort_values(ascending=False)
    total = cat_rev.sum()
    return CategoryStructureResponse(
        categories=cat_rev.index.tolist(),
        revenue=cat_rev.values.tolist(),
        percentages=(cat_rev / total * 100).round(2).values.tolist() if total > 0 else []
    )

@router.get("/structure/volume")
async def get_category_volume(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    cat_vol = df.groupby('category').size().sort_values(ascending=False)
    return {
        "categories": cat_vol.index.tolist(),
        "volume": cat_vol.values.tolist()
    }

@router.get("/structure/discounts")
async def get_discount_distribution(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    dist = df.groupby('discount_pct').size().sort_index()
    return {
        "discounts": [int(d) for d in dist.index.tolist()],
        "counts": dist.values.tolist()
    }

@router.get("/activity/heatmap", response_model=HeatmapResponse)
async def get_heatmap(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    pivot = df.pivot_table(index='day_of_week', columns='hour', values='revenue', aggfunc='sum', fill_value=0)
    pivot = pivot.reindex(index=range(7), columns=range(24), fill_value=0)
    return HeatmapResponse(
        days=["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"],
        hours=list(range(24)),
        z_values=pivot.values.tolist()
    )

@router.get("/variant11/avg_check", response_model=Variant11AvgCheckResponse)
async def get_variant11(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    pivot = df.pivot_table(index='clinic_name', columns='category', values='revenue', aggfunc='mean', fill_value=0)
    return Variant11AvgCheckResponse(
        categories=list(pivot.columns),
        clinics=list(pivot.index),
        avg_check_matrix=pivot.round(2).values.tolist()
    )

@router.get("/details", response_model=DetailTableResponse)
async def get_details(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    cols = ['appointment_date', 'clinic_name', 'category', 'service_name', 'quantity', 'revenue', 'patient_region']
    return DetailTableResponse(
        total_count=len(df),
        rows=df[cols].to_dict(orient='records')
    )

@router.get("/meta")
async def get_meta():
    df = await get_df()
    regions = sorted(df['patient_region'].dropna().unique().tolist())
    categories = sorted(df['category'].dropna().unique().tolist())
    clinics = sorted(df['clinic_name'].dropna().unique().tolist())
    return {
        "regions": regions, 
        "categories": categories, 
        "clinics": clinics
    }

@router.get("/clustering")
async def get_clustering(f: DashboardFilters = Depends(get_filters)):
    df = apply_filters(await get_df(), f)
    
    # HDBSCAN needs a minimum amount of data to be meaningful
    if len(df) < 10:
        return {"scatter": [], "interpretation": [], "colors": {}}

    # 1. Feature Engineering
    # Fill NaNs just in case (e.g., if a clinic name is missing)
    df['category'] = df['category'].fillna('Unknown')
    df['clinic_name'] = df['clinic_name'].fillna('Unknown')
    
    num_cols = ['price', 'quantity', 'discount_pct']
    # Scale numerical features
    scaler = StandardScaler()
    num_scaled = scaler.fit_transform(df[num_cols].fillna(0))
    
    # One-Hot Encode categorical feature
    df_cat = pd.get_dummies(df['category'], prefix='cat')
    
    # Combine into a single feature matrix
    features = np.hstack([num_scaled, df_cat.values])

    # 2. PCA for Clustering (95% variance)
    pca_cluster = PCA(n_components=0.95, random_state=42)
    features_pca_cluster = pca_cluster.fit_transform(features)
    
    # HDBSCAN requires at least 2 dimensions for some metrics, pad if PCA returned 1
    if features_pca_cluster.shape[1] < 2:
        features_pca_cluster = np.hstack([features_pca_cluster, np.zeros((len(df), 1))])

    # 3. HDBSCAN Clustering with dynamic hyperparameters
    min_cluster_size = max(2, int(len(df) * 0.05))
    min_samples = max(1, int(len(df) * 0.02))
    
    clusterer = hdbscan.HDBSCAN(
        min_cluster_size=min_cluster_size, 
        min_samples=min_samples, 
        metric='euclidean'
    )
    labels = clusterer.fit_predict(features_pca_cluster)

    # 4. PCA for Visualization (Always 2 components)
    pca_viz = PCA(n_components=2, random_state=42)
    features_pca_viz = pca_viz.fit_transform(features)

    # 5. Color Mapping
    # Distinct colors for clusters, gray for noise (-1)
    palette = ['#1f77b4', '#ff7f0e', '#2ca02c', '#d62728', '#9467bd', '#8c564b', '#e377c2', '#bcbd22', '#17becf']
    color_map = {i: palette[i % len(palette)] for i in range(max(labels) + 1)}
    color_map[-1] = '#999999' 

    # 6. Build Scatter Data
    scatter_data = [
        {"x": float(features_pca_viz[i, 0]), "y": float(features_pca_viz[i, 1]), "cluster": int(labels[i])}
        for i in range(len(df))
    ]

    # 7. Build Interpretation Data
    interpretation = []
    unique_labels = sorted(set(labels))
    # Move noise (-1) to the end of the list
    unique_labels = [l for l in unique_labels if l != -1] + ([-1] if -1 in labels else [])
    
    total = len(df)
    for lbl in unique_labels:
        mask = labels == lbl
        count = int(mask.sum())
        pct = round(count / total * 100, 1)
        
        cluster_df = df[mask]
        
        interpretation.append({
            "cluster": int(lbl),
            "count": count,
            "pct": pct,
            "mean_price": round(cluster_df['price'].mean(), 2),
            "mean_qty": round(cluster_df['quantity'].mean(), 2),
            "mean_disc": round(cluster_df['discount_pct'].mean(), 2),
            "top_category": cluster_df['category'].mode()[0] if not cluster_df['category'].mode().empty else 'N/A',
            "top_clinic": cluster_df['clinic_name'].mode()[0] if not cluster_df['clinic_name'].mode().empty else 'N/A',
            "color": color_map[lbl]
        })

    return {
        "scatter": scatter_data,
        "interpretation": interpretation,
        "colors": color_map
    }
export type RuntimeSelection = {
  provider?: string;
  model?: string;
  effort?: string;
};

export type RuntimeCatalog = {
  current_model?: string;
  current_effort?: string;
  providers: string[];
  models: { id: string; provider?: string; efforts?: string[] }[];
  efforts: string[];
};

// Some ACP programs use symbolic choices for their own configuration.
// Clearing the override already restores those settings.
export function concreteOption(id?: string) {
  return id &&
    !/^(auto|default|provider_default|unknown|inherit|__.*__)$/i.test(id)
    ? id
    : undefined;
}

// Reported values belong to this query, not to the saved settings. Never
// infer a value from the first available choice or persist it on form load.
export function runtimeValues(
  selection: RuntimeSelection,
  catalog?: RuntimeCatalog,
) {
  const explicit = concreteOption(selection.model);
  const model = explicit || concreteOption(catalog?.current_model);
  const mismatch =
    explicit && catalog?.current_model && explicit !== catalog.current_model;
  const effort =
    concreteOption(selection.effort) ||
    (mismatch ? undefined : concreteOption(catalog?.current_effort));
  return { model, effort };
}

/** Some programs report efforts only after switching to a specific model. */
export function modelEfforts(catalog: RuntimeCatalog, id?: string) {
  if (!id) return catalog.efforts;
  const model = catalog.models.find((item) => item.id === id);
  return model ? (model.efforts ?? catalog.efforts) : [];
}

export function changeModel(
  catalog: RuntimeCatalog,
  selection: RuntimeSelection,
  id: string,
  openCode: boolean,
): RuntimeSelection {
  const model = catalog.models.find((item) => item.id === id);
  const provider = openCode ? model?.provider : selection.provider;
  // Preserve an effort only when the new model explicitly supports it.
  return {
    ...(provider && { provider }),
    ...(model && { model: model.id }),
    ...(selection.effort &&
      model?.efforts?.includes(selection.effort) && {
        effort: selection.effort,
      }),
  };
}

export interface IChooseAdapterEntity {
  label: string;
  value: string;
  categories?: string[];
  legacy?: boolean;
  communityMaintained?: boolean;
}

export interface IPipelineEntity {
  label: string;
  value: string;
  emoji?: string;
}

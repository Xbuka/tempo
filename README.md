# tempo

![tempo logo](logo.jpg)

> "Palavras têm poder. Elas podem reerguer uma pessoa ou atingi-la com a força de mil feitiços."
> — *O Dono do Tempo*

Data-ML pipeline: ETL, medallion, verifiers.

Book 3 of *A Arma Escarlate* by Renata Ventura. "O tempo é impiedoso"
(time is relentless). "Palavras têm poder" (words have power). Data
flows through time and can lift or destroy.

## Setup

```bash
mise install   # installs the pinned tools and the secret-scan Git hook
```

The secret check is shared by every repo of the org: [how it works](https://github.com/Xbuka/quilombo/blob/main/docs/secrets.md).

## Apps

- **mefisto** — ETL / medallion. Guards transformations.
- **saci** — verifiers. Checks in the pipeline.
- **palavras** — data / ETL core. Turns raw words into trustworthy gold.

## Status

Work in progress. Vision and naming documented in the agent-harness repo.

## License

Licensed under [Apache-2.0](LICENSE). Redistributions must keep the [NOTICE](NOTICE) credit. `logo.jpg` is not covered.

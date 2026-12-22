/**
 * Made-up answers of POST /api/v1/flights/observations for the Mini App's
 * tests: a round trip with a change of airport on the outbound and a direct return.
 */
import type { AirportTime, FlightObservations, FlightObservationsRequest, ObservationDirection } from "../api/types";

export const OBSERVATION_REQUEST: FlightObservationsRequest = {
  origin: "ZRH",
  destination: "LHR",
  depart_date: "2027-01-23",
  return_date: "2027-01-24",
};

export const time = (local: string, offset: number): AirportTime => ({ local, utc_offset_minutes: offset });

export const OUTBOUND: ObservationDirection = {
  departure: time("2027-01-23T06:30", 60),
  arrival: time("2027-01-23T09:30", 0),
  duration_minutes: 240,
  legs: [
    {
      origin: "ZRH",
      destination: "LIN",
      departure: time("2027-01-23T06:30", 60),
      arrival: time("2027-01-23T07:25", 60),
      carrier: "LX",
      flight_number: "1630",
    },
    {
      origin: "BGY",
      destination: "LHR",
      departure: time("2027-01-23T08:45", 60),
      arrival: time("2027-01-23T09:30", 0),
      carrier: null,
      flight_number: null,
    },
  ],
  connections: [{ arrival_airport: "LIN", departure_airport: "BGY", minutes: 80, airport_change: true }],
};

export const INBOUND: ObservationDirection = {
  departure: time("2027-01-24T18:00", 0),
  arrival: time("2027-01-24T20:40", 60),
  duration_minutes: 100,
  legs: [
    {
      origin: "LHR",
      destination: "ZRH",
      departure: time("2027-01-24T18:00", 0),
      arrival: time("2027-01-24T20:40", 60),
      carrier: "LX",
      flight_number: "325",
    },
  ],
  connections: [],
};

export const ROUND_TRIP: FlightObservations = {
  price_kind: "cached_observation",
  currency: "CHF",
  trip_type: "round_trip",
  depart_date: "2027-01-23",
  return_date: "2027-01-24",
  status: "found",
  amounts_shown: true,
  observations: [
    {
      amount: "431.5",
      freshness: "t1",
      observed_at: "2026-12-21T09:18:27Z",
      observed_hours_ago: 2,
      baggage: "unknown",
      outbound: OUTBOUND,
      inbound: INBOUND,
    },
  ],
};
